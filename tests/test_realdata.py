"""Real-data integration: database/artifact selection, metadata mapping, covers/links, data-mode guard, pagination.

Two kinds of checks:
  * always-run tests on a tiny TEST-ONLY file set in the Goodbooks-10k layout ("Fixture Book NN", kind=dataset);
  * tests against the REAL imported database (instance/real/horoof.db + data/raw/books.csv), skipped when those files
    are absent. They only read it (or a temporary copy), never modify it.
"""
import json
import os
import re
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

from horoof import create_app, db
from horoof.config import default_config
from horoof.ml import data as dataio
from horoof.services import books as books_svc
from horoof.services import datamode
from horoof.services import users as users_svc
from horoof.services.ingest import IngestError, backfill_isbn, ingest_dataset
from horoof.services.models import ModelManager

from .helpers import SAMPLE_DIR

ROOT = Path(__file__).resolve().parents[1]
REAL_DB = ROOT / "instance" / "real" / "horoof.db"
REAL_CSV = ROOT / "data" / "raw" / "books.csv"
REAL_BUNDLE = ROOT / "artifacts" / "real"
N_BOOKS = 40
_TMP = {}


def isbn13_of(core12: str) -> str:
    return core12 + str((10 - sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(core12)) % 10) % 10)


def isbn10_of(core9: str) -> str:
    total = sum((10 - i) * int(d) for i, d in enumerate(core9))
    c = (11 - total % 11) % 11
    return core9 + ("X" if c == 10 else str(c))


def csv_isbn10(i: int) -> str:
    """A valid ISBN-10 whose leading zero is lost, exactly like the real books.csv. TEST DATA ONLY."""
    n = i
    while True:
        full = isbn10_of("0" + str(10000000 + n * 7919)[:8])
        if not full.endswith("X"):
            return str(int(full))
        n += 1


def make_fixture(path: Path) -> pd.DataFrame:
    """A small Goodbooks-10k-shaped dataset with the real file's quirks. TEST DATA ONLY."""
    path.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(1, N_BOOKS + 1):
        gid = 5000 + i
        row = dict(book_id=i, goodreads_book_id=gid, best_book_id=gid, work_id=9000 + i,
                   authors=f"Fixture Author {i % 7}", original_publication_year=float(1950 + i),
                   title=f"Fixture Book {i:02d}" + (" " if i % 9 == 0 else ""), language_code="eng",
                   average_rating=3.0 + (i % 20) / 10, ratings_count=100 * i,
                   image_url=f"https://images.gr-assets.com/books/1400000000m/{gid}.jpg",
                   isbn=csv_isbn10(i) if i % 4 else "", isbn13=float(isbn13_of(f"97801{i:07d}")) if i % 5 == 0 else float("nan"))
        rows.append(row)
    books = pd.DataFrame(rows)
    books.loc[books.book_id == 2, "image_url"] = "https://s.gr-assets.com/assets/nophoto/book/111x148-bcc042a9.png"
    books.loc[books.book_id == 3, "image_url"] = "https://images.gr-assets.com/books/1400000000m/99999.jpg"   # id of another book
    books.loc[books.book_id == 4, "image_url"] = "http://images.gr-assets.com/books/1400000000m/5004.jpg"      # not https
    books.loc[books.book_id == 6, "isbn"] = "123456788"                                                     # bad check digit
    books.loc[books.book_id == 7, "isbn13"] = 9780000000001.0                                               # corrupted ISBN-13
    books.loc[books.book_id == 11, ["title", "authors"]] = ["Fixture Twin", "Author A"]
    books.loc[books.book_id == 12, ["title", "authors"]] = ["Fixture Twin", "Author B"]                   # same title, other book
    books.to_csv(path / "books.csv", index=False)
    rng = np.random.default_rng(3)
    ratings = [(u, b, int(rng.integers(1, 6))) for u in range(1, 61) for b in rng.choice(np.arange(1, N_BOOKS + 1), 14, replace=False)]
    pd.DataFrame(ratings, columns=["user_id", "book_id", "rating"]).to_csv(path / "ratings.csv", index=False)
    pd.DataFrame({"goodreads_book_id": [5000 + i for i in range(1, N_BOOKS + 1)] * 2,
                  "tag_id": [1] * N_BOOKS + [2] * N_BOOKS, "count": list(range(N_BOOKS)) * 2}).to_csv(path / "book_tags.csv", index=False)
    pd.DataFrame({"tag_id": [1, 2], "tag_name": ["science-fiction", "fantasy"]}).to_csv(path / "tags.csv", index=False)
    (path / "data_source.json").write_text(json.dumps({"kind": "dataset", "name": "Goodbooks fixture (test only)"}))
    return books


def setUpModule():
    tmp = Path(tempfile.mkdtemp(prefix="horoof_real_"))
    _TMP["dir"] = tmp
    _TMP["books"] = make_fixture(tmp / "fixture")
    conn = db.connect(tmp / "fixture.db"); db.migrate(conn)
    _TMP["report"] = ingest_dataset(conn, tmp / "fixture"); conn.close()
    conn = db.connect(tmp / "sample.db"); db.migrate(conn); ingest_dataset(conn, SAMPLE_DIR); conn.close()


def tearDownModule():
    shutil.rmtree(_TMP["dir"], ignore_errors=True)


def make_app(db_name="fixture.db", mode="auto", art="art", copy=True, **extra):
    tmp = Path(tempfile.mkdtemp(dir=_TMP["dir"]))
    target = tmp / db_name
    shutil.copy(_TMP["dir"] / db_name, target) if copy else None
    app = create_app({"DATABASE": str(target), "INSTANCE_DIR": str(tmp), "ARTIFACT_DIR": str(tmp / art), "LOG_DIR": str(tmp / "log"),
                      "TESTING": True, "SECRET_KEY": "k", "DATA_MODE": mode, **extra})
    return app, tmp, target


# ======================================================================================
class IsbnAndCoverHelperTests(unittest.TestCase):
    def test_isbn10_is_repaired_only_when_the_check_digit_proves_it(self):
        self.assertEqual(dataio.clean_isbn10("439023483"), "0439023483")      # the real file lost the leading zero
        self.assertEqual(dataio.clean_isbn10("0439023483"), "0439023483")
        self.assertEqual(dataio.clean_isbn10("080442957X"), "080442957X")
        self.assertEqual(dataio.clean_isbn10("0-439-02348-3"), "0439023483")
        for bad in ("123456788", "0439023484", "abc", "", None, float("nan"), "12345678901", "X123456789"):
            self.assertEqual(dataio.clean_isbn10(bad), "", repr(bad))

    def test_isbn13_is_kept_only_if_valid_as_given_and_never_repaired(self):
        self.assertEqual(dataio.clean_isbn13(9780439554930.0), "9780439554930")
        self.assertEqual(dataio.clean_isbn13("9780439554930"), "9780439554930")
        self.assertEqual(dataio.clean_isbn13(9780679783270.0), "")            # corrupted by float rounding in the CSV
        for bad in (None, float("nan"), "", "123", "97804395549301"):
            self.assertEqual(dataio.clean_isbn13(bad), "", repr(bad))

    def test_cover_url_requires_the_books_own_goodreads_id(self):
        good = "https://images.gr-assets.com/books/1447303603m/2767052.jpg"
        self.assertEqual(books_svc.cover_url_for(good, 2767052, "dataset"), good)
        self.assertEqual(books_svc.cover_url_for(good, "2767052", "dataset"), good)
        for url, gid, src in ((good, 1, "dataset"),                                                  # another book's id
                              ("https://s.gr-assets.com/assets/nophoto/book/111x148-bcc042a9.png", 2767052, "dataset"),
                              ("http://images.gr-assets.com/books/1447303603m/2767052.jpg", 2767052, "dataset"),
                              ("https://evil.example/books/1447303603m/2767052.jpg", 2767052, "dataset"),
                              ("https://images.gr-assets.com.evil.example/books/1m/2767052.jpg", 2767052, "dataset"),
                              ("javascript:alert(1)", 2767052, "dataset"), ("", 2767052, "dataset"), (None, 2767052, "dataset"),
                              (good, None, "dataset"), (good, 2767052, "sample"), (good, 2767052, "admin")):
            self.assertIsNone(books_svc.cover_url_for(url, gid, src), (url, gid, src))

    def test_goodreads_link_is_built_from_the_dataset_id_only(self):
        self.assertEqual(books_svc.goodreads_url_for(2767052, "dataset"), "https://www.goodreads.com/book/show/2767052")
        self.assertIsNone(books_svc.goodreads_url_for(None, "dataset"))
        self.assertIsNone(books_svc.goodreads_url_for(2767052, "sample"))


# ======================================================================================
class FixtureIngestMappingTests(unittest.TestCase):
    def test_database_rows_equal_the_source_records(self):
        csv = _TMP["books"].set_index("book_id")
        conn = db.connect(_TMP["dir"] / "fixture.db")
        rows = {r["id"]: r for r in conn.execute("SELECT * FROM books")}
        self.assertEqual(set(rows), set(csv.index))
        for bid, r in rows.items():
            src = csv.loc[bid]
            self.assertEqual(r["title"], src["title"].strip(), bid)
            self.assertEqual(r["authors"], src["authors"], bid)
            self.assertEqual(r["goodreads_book_id"], src["goodreads_book_id"], bid)
            self.assertEqual(r["original_publication_year"], int(src["original_publication_year"]), bid)
            self.assertAlmostEqual(r["average_rating"], src["average_rating"], places=9)
            self.assertEqual(r["ratings_count"], src["ratings_count"], bid)
            self.assertEqual(r["source"], "dataset")
        self.assertEqual(db.get_setting(conn, "data_source_kind"), "dataset")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM books WHERE source != 'dataset'").fetchone()[0], 0)
        conn.close()

    def test_isbn_columns_hold_only_checksum_valid_values_and_nothing_is_invented(self):
        conn = db.connect(_TMP["dir"] / "fixture.db")
        by_id = {r["id"]: r for r in conn.execute("SELECT id, isbn, isbn13 FROM books")}
        self.assertEqual(by_id[1]["isbn"], dataio.clean_isbn10(_TMP["books"].set_index("book_id").loc[1, "isbn"]))
        self.assertNotEqual(by_id[1]["isbn"], "")
        self.assertEqual(by_id[4]["isbn"], "")                  # source value empty -> stays unavailable
        self.assertEqual(by_id[6]["isbn"], "")                  # bad check digit -> dropped, not guessed
        self.assertEqual(by_id[7]["isbn13"], "")                # corrupted ISBN-13 -> dropped
        self.assertTrue(by_id[5]["isbn13"].startswith("97801"))
        for r in by_id.values():
            self.assertTrue(r["isbn"] == dataio.clean_isbn10(r["isbn"]))
            self.assertTrue(r["isbn13"] == dataio.clean_isbn13(r["isbn13"]))
        conn.close()

    def test_backfill_fills_isbn_without_touching_ratings_or_marking_the_model_stale(self):
        tmp = Path(tempfile.mkdtemp(dir=_TMP["dir"]))
        shutil.copy(_TMP["dir"] / "fixture.db", tmp / "b.db")
        conn = db.connect(tmp / "b.db")
        conn.execute("UPDATE books SET isbn='', isbn13=''"); db.set_setting(conn, "model_stale", "0")
        before = conn.execute("SELECT COUNT(*) FROM dataset_ratings").fetchone()[0]
        res = backfill_isbn(conn, _TMP["dir"] / "fixture")
        self.assertEqual(res["updated"], N_BOOKS)
        self.assertGreater(res["with_isbn10"], 20)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM dataset_ratings").fetchone()[0], before)
        self.assertEqual(db.get_setting(conn, "model_stale"), "0")
        # a file whose goodreads ids disagree can never write onto other books
        other = tmp / "other"; shutil.copytree(_TMP["dir"] / "fixture", other)
        b = pd.read_csv(other / "books.csv"); b["goodreads_book_id"] += 1; b.to_csv(other / "books.csv", index=False)
        conn.execute("UPDATE books SET isbn='', isbn13=''")
        self.assertEqual(backfill_isbn(conn, other)["updated"], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM books WHERE isbn != ''").fetchone()[0], 0)
        with self.assertRaises(IngestError):
            backfill_isbn(conn, SAMPLE_DIR)
        conn.close()

    def test_same_title_different_books_keep_their_own_ids(self):
        conn = db.connect(_TMP["dir"] / "fixture.db")
        twins = conn.execute("SELECT id, authors FROM books WHERE title='Fixture Twin' ORDER BY id").fetchall()
        self.assertEqual([(r["id"], r["authors"]) for r in twins], [(11, "Author A"), (12, "Author B")])
        conn.close()


class IngestProtectsAgainstMixingTests(unittest.TestCase):
    def snapshot(self, conn):
        return [tuple(r) for r in conn.execute("SELECT id, title, source FROM books ORDER BY id")]

    def test_sample_cannot_be_imported_into_a_real_database_nor_the_reverse(self):
        for db_name, folder, held in (("fixture.db", SAMPLE_DIR, "real dataset"), ("sample.db", _TMP["dir"] / "fixture", "synthetic")):
            tmp = Path(tempfile.mkdtemp(dir=_TMP["dir"])); shutil.copy(_TMP["dir"] / db_name, tmp / "x.db")
            conn = db.connect(tmp / "x.db"); before = self.snapshot(conn)
            with self.assertRaises(IngestError) as cm:
                ingest_dataset(conn, folder)
            self.assertIn(held, str(cm.exception))
            self.assertEqual(self.snapshot(conn), before)             # nothing was overwritten
            conn.close()

    def test_reimporting_the_same_kind_and_admin_only_databases_still_work(self):
        tmp = Path(tempfile.mkdtemp(dir=_TMP["dir"])); shutil.copy(_TMP["dir"] / "fixture.db", tmp / "x.db")
        conn = db.connect(tmp / "x.db")
        self.assertEqual(ingest_dataset(conn, _TMP["dir"] / "fixture")["books"], N_BOOKS)
        conn.execute("DELETE FROM books"); conn.execute("INSERT INTO books(id, title, source) VALUES (900001, 'Admin book', 'admin')")
        conn.commit()
        self.assertEqual(ingest_dataset(conn, SAMPLE_DIR)["kind"], "sample")   # an admin-only DB has no kind to protect
        conn.close()


# ======================================================================================
class FixtureWebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.tmp, cls.db_path = make_app("fixture.db", "real", COVER_MODE="server")
        cls.client = cls.app.test_client()
        cls.conn = db.connect(cls.db_path)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def title_of(self, html):
        return re.search(r"<h1>(.*?)</h1>", html).group(1)

    def test_book_pages_show_the_imported_record_for_every_id(self):
        for row in self.conn.execute("SELECT id, title, authors FROM books ORDER BY id"):
            r = self.client.get(f"/books/{row['id']}")
            self.assertEqual(r.status_code, 200, row["id"])
            html = r.get_data(as_text=True)
            self.assertEqual(self.title_of(html), row["title"])
            self.assertIn(row["authors"], html)
            self.assertNotIn("نسخة تجريبية", html)             # never the synthetic banner on real data
        self.assertEqual(self.client.get(f"/books/{N_BOOKS + 1}").status_code, 404)
        self.assertEqual(self.client.get("/books/0").status_code, 404)

    def test_detail_shows_isbn_and_goodreads_link_or_marks_them_unavailable(self):
        html = self.client.get("/books/1").get_data(as_text=True)
        isbn = self.conn.execute("SELECT isbn FROM books WHERE id=1").fetchone()[0]
        self.assertIn(f'<dd dir="ltr">{isbn}</dd>', html)
        self.assertIn('href="https://www.goodreads.com/book/show/5001"', html)
        self.assertIn('rel="noopener noreferrer nofollow"', html)
        self.assertIn("ولم يُفحص اتصاله", html)                                        # never claims the link was checked
        no_isbn = self.client.get("/books/4").get_data(as_text=True)                    # source had no ISBN
        self.assertRegex(no_isbn, r"<dt>ISBN-10</dt><dd dir=\"ltr\">غير متوفر</dd>")
        self.assertNotIn("<dt>ISBN-13</dt>", self.client.get("/books/7").get_data(as_text=True))  # corrupted -> omitted
        self.assertIn("<dt>ISBN-13</dt>", self.client.get("/books/5").get_data(as_text=True))
        self.assertIn("لا يوجد وصف لهذا الكتاب في البيانات", html)                     # description is not invented

    def test_cover_img_only_for_books_with_an_identifier_matched_source(self):
        def cover_state(book_id):
            html = self.client.get(f"/books/{book_id}").get_data(as_text=True)
            main = html.split('<div class="detail-body">')[0]
            return re.findall(r'<img class="cover-img" src="([^"]+)"', main), "data-cover-note hidden" in main
        self.assertEqual(cover_state(1), (["/covers/1"], True))          # own goodreads id in the URL -> candidate
        self.assertEqual(cover_state(2), (["/covers/2"], True))          # nophoto, but a valid ISBN -> Open Library candidate
        img, hidden = cover_state(4)                                      # http URL and no ISBN -> nothing authentic to show
        self.assertEqual(img, []); self.assertFalse(hidden)
        self.assertIn("الغلاف غير متاح", self.client.get("/books/4").get_data(as_text=True))
        csp = self.client.get("/").headers["Content-Security-Policy"]
        self.assertIn("img-src 'self' data:;", csp)                      # covers are served from our own origin

    def test_search_cards_link_to_the_book_with_the_same_title(self):
        seen = 0
        for q in ("fixture", "fixture author 3", "twin"):
            for page in (1, 2, 3):
                res = books_svc.search_books(self.conn, q, None, page, None)
                for card in res["cards"]:
                    row = self.conn.execute("SELECT title FROM books WHERE id=?", (card["id"],)).fetchone()
                    self.assertEqual(card["title"], row["title"])
                    seen += 1
        self.assertGreater(seen, 20)
        html = self.client.get("/search?q=twin").get_data(as_text=True)
        ids = [int(x) for x in re.findall(r'<h3><a href="/books/(\d+)"', html)]
        self.assertEqual(sorted(ids), [11, 12])

    def test_pagination_is_bounded_and_survives_bad_pages(self):
        res = books_svc.search_books(self.conn, "fixture", None, 1, None)
        self.assertEqual(len(res["cards"]), books_svc.PAGE_SIZE)
        self.assertEqual(res["total"], N_BOOKS)
        self.assertEqual(res["pages"], -(-N_BOOKS // books_svc.PAGE_SIZE))
        last = books_svc.search_books(self.conn, "fixture", None, res["pages"], None)
        self.assertEqual(len(last["cards"]), N_BOOKS - books_svc.PAGE_SIZE * (res["pages"] - 1))
        self.assertEqual(books_svc.search_books(self.conn, "fixture", None, 999, None)["cards"], [])
        self.assertEqual(books_svc.search_books(self.conn, "fixture", None, -4, None)["page"], 1)
        pages = [c["id"] for p in range(1, res["pages"] + 1) for c in books_svc.search_books(self.conn, "fixture", None, p, None)["cards"]]
        self.assertEqual(len(pages), len(set(pages)))          # no book repeated across pages
        for q in ("/search?q=fixture&page=abc", "/search?q=fixture&page=9999", "/search?q=fixture&page=-1"):
            self.assertEqual(self.client.get(q).status_code, 200, q)
        self.assertLessEqual(len(self.client.get("/search?q=fixture").get_data(as_text=True).split('class="card book"')) - 1, books_svc.PAGE_SIZE)

    def test_recommendations_reference_only_books_of_the_active_database(self):
        ids_in_db = {r["id"] for r in self.conn.execute("SELECT id FROM books")}
        titles = {r["id"]: r["title"] for r in self.conn.execute("SELECT id, title FROM books")}
        for url in ("/api/recommendations?mine=0", "/api/recommendations?goals=science&mine=0"):
            data = self.client.get(url).get_json()
            self.assertTrue(data["ok"], url)
            self.assertGreater(len(data["results"]), 0)
            for item in data["results"]:
                self.assertIn(item["id"], ids_in_db)
                self.assertEqual(item["title"], titles[item["id"]])
        self.assertEqual(self.client.get("/recommendations").status_code, 200)
        bundle = self.app.extensions["models"].info()
        self.assertEqual(bundle["data_source_kind"], "dataset")
        self.assertEqual(bundle["db_id"], db.get_db_id(self.conn))
        # similar books come from the same database too
        html = self.client.get("/books/1").get_data(as_text=True)
        for bid in re.findall(r'<h3><a href="/books/(\d+)"', html):
            self.assertIn(int(bid), ids_in_db)

    def test_home_popular_list_is_the_top_of_this_database(self):
        top = [r["id"] for r in self.conn.execute("SELECT id FROM books ORDER BY ratings_count DESC, average_rating DESC LIMIT 8")]
        self.assertEqual(books_svc.popular_ids(self.conn, 8), top)
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn(f'href="/books/{top[0]}"', html)
        for r in self.conn.execute("SELECT title FROM books WHERE source != 'dataset'"):
            self.fail(r)
        self.assertNotIn("Dune", html)


# ======================================================================================
class DataModeGuardTests(unittest.TestCase):
    def test_real_mode_never_falls_back_to_synthetic_data(self):
        app, tmp, path = make_app("sample.db", "real")
        c = app.test_client()
        for url in ("/", "/search?q=dune", "/books/1", "/goals", "/recommendations", "/about", "/api/search?q=dune",
                    "/api/recommendations"):
            r = c.get(url)
            body = r.get_data(as_text=True)
            self.assertEqual(r.status_code, 503, url)
            self.assertNotIn("Dune", body)
            self.assertNotIn("Frank Herbert", body)
            self.assertNotIn(str(tmp), body)                       # no internal paths for visitors
            self.assertNotIn("horoof_real_", body)
        self.assertIn("بيانات الكتب الحقيقية غير متاحة", c.get("/").get_data(as_text=True))
        self.assertFalse(c.get("/api/recommendations").get_json()["ok"])
        self.assertEqual(c.get("/login").status_code, 200)         # sign-in and static files stay reachable
        self.assertEqual(c.get("/static/css/app.css").status_code, 200)
        self.assertFalse(list((tmp / "art").glob("*.joblib")) if (tmp / "art").exists() else [])   # no model built from the wrong data

    def test_demo_mode_refuses_real_data_and_auto_mode_labels_the_sample(self):
        app, _, _ = make_app("fixture.db", "demo")
        self.assertEqual(app.test_client().get("/").status_code, 503)
        app, _, _ = make_app("sample.db", "demo")
        self.assertEqual(app.test_client().get("/").status_code, 200)
        app, _, _ = make_app("sample.db", "auto")
        self.assertIn("نسخة تجريبية", app.test_client().get("/").get_data(as_text=True))
        app, _, _ = make_app("fixture.db", "auto")
        self.assertNotIn("نسخة تجريبية", app.test_client().get("/").get_data(as_text=True))

    def test_empty_or_mixed_databases(self):
        tmp = Path(tempfile.mkdtemp(dir=_TMP["dir"]))
        empty = create_app({"DATABASE": str(tmp / "e.db"), "INSTANCE_DIR": str(tmp), "ARTIFACT_DIR": str(tmp / "a"), "LOG_DIR": str(tmp / "l"),
                            "TESTING": True, "SECRET_KEY": "k", "DATA_MODE": "real"})
        self.assertEqual(empty.test_client().get("/").status_code, 503)
        tmp2 = Path(tempfile.mkdtemp(dir=_TMP["dir"]))
        auto_empty = create_app({"DATABASE": str(tmp2 / "e.db"), "INSTANCE_DIR": str(tmp2), "ARTIFACT_DIR": str(tmp2 / "a"), "LOG_DIR": str(tmp2 / "l"),
                                 "TESTING": True, "SECRET_KEY": "k", "DATA_MODE": "auto"})
        r = auto_empty.test_client().get("/")
        self.assertEqual(r.status_code, 200)                         # the existing friendly "no books yet" page
        self.assertIn("لا توجد كتب بعد", r.get_data(as_text=True))
        app, _, path = make_app("fixture.db", "auto")
        conn = db.connect(path)
        conn.execute("INSERT INTO books(id, title, source) VALUES (777777, 'Smuggled sample book', 'sample')"); conn.commit()
        for mode_app in (app,):
            r = mode_app.test_client().get("/")
            self.assertEqual(r.status_code, 503)
            self.assertNotIn("Smuggled", r.get_data(as_text=True))
        self.assertEqual(datamode.problem(conn, "auto"), "mixed_sample_and_real_books")
        conn.close()

    def test_invalid_mode_value_is_rejected_loudly(self):
        with mock.patch.dict(os.environ, {"HOROOF_DATA_MODE": "reel"}):
            with self.assertRaises(ValueError):
                default_config()
        with mock.patch.dict(os.environ, {"HOROOF_DATA_MODE": "REAL"}):
            self.assertEqual(default_config()["DATA_MODE"], "real")

    def test_admin_diagnostics_show_names_and_counts_but_ordinary_users_get_nothing(self):
        app, tmp, path = make_app("fixture.db", "real")
        conn = db.connect(path)
        users_svc.create_user(conn, "boss", "boss@example.com", "Boss", "Adm1nPass!x", is_admin=True)
        users_svc.create_user(conn, "plain", "plain@example.com", "Plain", "Passw0rd!x"); conn.close()

        def login(name, pw):
            c = app.test_client()
            tok = re.search(r'name="csrf-token" content="([^"]+)"', c.get("/about").get_data(as_text=True)).group(1)
            c.post("/login", data={"identifier": name, "password": pw, "csrf_token": tok}); return c
        boss = login("boss", "Adm1nPass!x")
        html = boss.get("/admin/").get_data(as_text=True)
        self.assertEqual(boss.get("/admin/").status_code, 200)
        self.assertIn("وضع البيانات", html)
        self.assertIn("fixture.db", html)
        self.assertIn("القاعدة متسقة مع الوضع المضبوط", html)
        self.assertNotIn(str(tmp), html)                               # file NAME only, never the path
        self.assertNotIn("test-secret", html)
        self.assertEqual(login("plain", "Passw0rd!x").get("/admin/").status_code, 403)
        # a mismatching deployment is flagged to the admin while visitors only get the safe page
        app2, tmp2, path2 = make_app("sample.db", "real")
        conn2 = db.connect(path2); users_svc.create_user(conn2, "boss", "boss@example.com", "Boss", "Adm1nPass!x", is_admin=True); conn2.close()
        boss2 = app2.test_client()
        tok = re.search(r'name="csrf-token" content="([^"]+)"', boss2.get("/about").get_data(as_text=True)).group(1)
        boss2.post("/login", data={"identifier": "boss", "password": "Adm1nPass!x", "csrf_token": tok})
        h2 = boss2.get("/admin/").get_data(as_text=True)
        self.assertIn("الموقع لا يعرض الكتب للزوار الآن", h2)
        self.assertIn("database_kind_is_sample", h2)


class ArtifactIsolationTests(unittest.TestCase):
    def test_a_custom_database_gets_its_own_artifact_folder(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in ("HOROOF_DB", "HOROOF_ARTIFACT_DIR"):
                os.environ.pop(k, None)
            self.assertEqual(Path(default_config()["ARTIFACT_DIR"]), ROOT / "artifacts")
            os.environ["HOROOF_DB"] = str(_TMP["dir"] / "somewhere" / "real.db")
            cfg = default_config()
            self.assertEqual(Path(cfg["ARTIFACT_DIR"]), (_TMP["dir"] / "somewhere" / "real_artifacts").resolve())
            self.assertNotEqual(Path(cfg["ARTIFACT_DIR"]), ROOT / "artifacts")
            os.environ["HOROOF_ARTIFACT_DIR"] = str(_TMP["dir"] / "explicit")
            self.assertEqual(default_config()["ARTIFACT_DIR"], str(_TMP["dir"] / "explicit"))

    def test_a_model_built_from_another_database_is_never_served(self):
        app, tmp, path = make_app("fixture.db", "auto")
        c = app.test_client(); c.get("/")                                        # builds + saves the bundle for this database
        meta = json.loads((tmp / "art" / "model_meta.json").read_text())
        self.assertEqual(meta["db_id"], db.get_db_id(db.connect(path)))
        conn = db.connect(path)
        mgr = ModelManager(app.config)
        bundle, _ = mgr.get(conn)
        self.assertTrue(ModelManager.belongs_to(conn, bundle))
        # same book ids but a different database identity -> foreign
        other = db.connect(_TMP["dir"] / "fixture.db"); other_id = db.get_db_id(other); other.close()
        self.assertNotEqual(other_id, db.get_db_id(conn))
        conn.execute("UPDATE app_settings SET value='another-database' WHERE key='db_id'"); conn.commit()
        self.assertFalse(ModelManager.belongs_to(conn, bundle))
        fresh = ModelManager(app.config)
        rebuilt, _ = fresh.get(conn)
        self.assertEqual(rebuilt.meta["db_id"], "another-database")             # rebuilt for THIS database
        self.assertTrue(ModelManager.belongs_to(conn, rebuilt))
        # other data source label / kind -> foreign
        conn.execute("UPDATE app_settings SET value='Some other source' WHERE key='data_source_label'"); conn.commit()
        self.assertFalse(ModelManager.belongs_to(conn, rebuilt))
        conn.execute("UPDATE app_settings SET value='sample' WHERE key='data_source_kind'"); conn.commit()
        self.assertFalse(ModelManager.belongs_to(conn, rebuilt))
        conn.close()

    def test_legacy_artifacts_without_db_id_are_accepted_when_kind_and_label_match(self):
        app, tmp, path = make_app("fixture.db", "auto")
        conn = db.connect(path)
        bundle, _ = ModelManager(app.config).get(conn)
        bundle.meta.pop("db_id")
        self.assertTrue(ModelManager.belongs_to(conn, bundle))
        conn.close()


# ======================================================================================
@unittest.skipUnless(REAL_DB.exists() and REAL_CSV.exists(), "real database / data/raw not present")
class RealDatabaseReadOnlyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True); cls.conn.row_factory = sqlite3.Row
        cls.csv = pd.read_csv(REAL_CSV, dtype={"isbn": str}).set_index("book_id")

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def test_the_database_is_the_real_dataset_and_contains_no_sample_rows(self):
        self.assertEqual(self.conn.execute("SELECT value FROM app_settings WHERE key='data_source_kind'").fetchone()[0], "dataset")
        self.assertEqual({r["source"]: r["n"] for r in self.conn.execute("SELECT source, COUNT(*) n FROM books GROUP BY source")},
                         {"dataset": len(self.csv)})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM books WHERE title LIKE 'Fixture%'").fetchone()[0], 0)

    def test_every_book_equals_its_books_csv_record(self):
        n = 0
        for r in self.conn.execute("SELECT * FROM books"):
            src = self.csv.loc[r["id"]]
            self.assertEqual(r["title"], src["title"].strip(), r["id"])
            self.assertEqual(r["authors"], src["authors"], r["id"])
            self.assertEqual(r["goodreads_book_id"], src["goodreads_book_id"], r["id"])
            self.assertEqual(r["ratings_count"], src["ratings_count"], r["id"])
            self.assertAlmostEqual(r["average_rating"], src["average_rating"], places=9)
            year = None if pd.isna(src["original_publication_year"]) else int(src["original_publication_year"])
            self.assertEqual(r["original_publication_year"], year, r["id"])
            self.assertEqual(r["isbn"], dataio.clean_isbn10(src["isbn"]), r["id"])
            self.assertEqual(r["isbn13"], dataio.clean_isbn13(src["isbn13"]), r["id"])
            n += 1
        self.assertEqual(n, len(self.csv))

    def test_no_two_books_share_title_and_authors_and_goodreads_ids_are_unique(self):
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM (SELECT 1 FROM books GROUP BY title, authors HAVING COUNT(*) > 1)").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) - COUNT(DISTINCT goodreads_book_id) FROM books").fetchone()[0], 0)

    def test_every_cover_url_is_the_books_own_and_placeholders_are_rejected(self):
        with_cover = without = 0
        for r in self.conn.execute("SELECT id, goodreads_book_id, source FROM books"):
            url = self.csv.loc[r["id"], "image_url"]
            got = books_svc.cover_url_for(url, r["goodreads_book_id"], r["source"])
            if "nophoto" in url:
                self.assertIsNone(got); without += 1
            else:
                self.assertEqual(got, url); with_cover += 1
        self.assertEqual((with_cover, without), (6668, 3332))


@unittest.skipUnless(REAL_DB.exists() and REAL_CSV.exists() and (REAL_BUNDLE / "model_bundle.joblib").exists(),
                     "real database / trained real model not present")
class RealDatabaseWebTests(unittest.TestCase):
    """Runs the site on a temporary COPY of the real database and model (the originals are never modified)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="horoof_realweb_"))
        shutil.copy(REAL_DB, cls.tmp / "real.db")
        (cls.tmp / "art").mkdir()
        for f in ("model_bundle.joblib", "model_meta.json"):
            shutil.copy(REAL_BUNDLE / f, cls.tmp / "art" / f)
        cls.app = create_app({"DATABASE": str(cls.tmp / "real.db"), "INSTANCE_DIR": str(cls.tmp), "ARTIFACT_DIR": str(cls.tmp / "art"),
                              "LOG_DIR": str(cls.tmp / "log"), "TESTING": True, "SECRET_KEY": "k", "DATA_MODE": "real", "COVER_MODE": "server"})
        cls.client = cls.app.test_client()
        cls.conn = db.connect(cls.tmp / "real.db")

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_home_search_detail_and_recommendations_use_the_real_books(self):
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertNotIn("نسخة تجريبية", home.get_data(as_text=True))
        top = self.conn.execute("SELECT id, title FROM books ORDER BY ratings_count DESC, average_rating DESC LIMIT 1").fetchone()
        self.assertIn(f'href="/books/{top["id"]}"', home.get_data(as_text=True))
        detail = self.client.get("/books/1").get_data(as_text=True)
        self.assertIn("<h1>The Hunger Games (The Hunger Games, #1)</h1>", detail)
        self.assertIn("Suzanne Collins", detail)
        self.assertIn('href="https://www.goodreads.com/book/show/2767052"', detail)
        self.assertIn('<dd dir="ltr">0439023483</dd>', detail)
        self.assertIn('src="/covers/1"', detail)
        found = self.client.get("/search?q=harry+potter").get_data(as_text=True)
        for bid in re.findall(r'<h3><a href="/books/(\d+)"', found):
            text = self.conn.execute("SELECT search_text FROM books WHERE id=?", (bid,)).fetchone()["search_text"]
            self.assertTrue("harry" in text and "potter" in text, bid)       # search also matches tags, so check the indexed text
        data = self.client.get("/api/recommendations?goals=science&mine=0").get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["results"]), 24)
        for item in data["results"]:
            row = self.conn.execute("SELECT title, source FROM books WHERE id=?", (item["id"],)).fetchone()
            self.assertEqual((item["title"], row["source"]), (row["title"], "dataset"))
        meta = self.app.extensions["models"].info()
        self.assertEqual((meta["data_source_kind"], meta["n_books"]), ("dataset", 10000))

    def test_search_pagination_never_renders_thousands_of_cards(self):
        html = self.client.get("/search?q=the").get_data(as_text=True)
        self.assertEqual(html.count('class="card book"'), books_svc.PAGE_SIZE)
        res = books_svc.search_books(self.conn, "the", None, 1, None)
        self.assertGreater(res["total"], 5000)
        self.assertEqual(self.client.get("/search?q=the&page=100000").status_code, 200)

    def test_admin_listing_is_paginated(self):
        users_svc.create_user(self.conn, "realboss", "realboss@example.com", "Boss", "Adm1nPass!x", is_admin=True)
        c = self.app.test_client()
        tok = re.search(r'name="csrf-token" content="([^"]+)"', c.get("/about").get_data(as_text=True)).group(1)
        c.post("/login", data={"identifier": "realboss", "password": "Adm1nPass!x", "csrf_token": tok})
        r = c.get("/admin/books")
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(r.get_data(as_text=True)), 2_000_000)      # one page, not 10,000 rows
        self.assertIn("وضع البيانات", c.get("/admin/").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
