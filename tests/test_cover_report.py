"""Cover coverage report and the unified 'cover not available' placeholder. Temp copies of the fixture database only (the
real database and its WAL/SHM are never opened); no network (sockets blocked); every image is generated TEST data."""
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from PIL import Image

from horoof import db
from horoof.services import covers

from . import test_realdata as rd
from .test_realdata import make_app

ROOT = Path(__file__).resolve().parents[1]


def setUpModule():
    rd.setUpModule()


def tearDownModule():
    rd.tearDownModule()


def img(color, w=200, h=300):
    buf = io.BytesIO(); Image.new("RGB", (w, h), color).save(buf, "JPEG"); return buf.getvalue()


def _refuse(*a, **k):
    raise AssertionError("network access attempted")


class Base(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(socket.socket, "connect", _refuse); p.start(); self.addCleanup(p.stop)
        covers.reset_breaker()
        self.app, self.tmp, self.path = make_app("fixture.db", "real", COVER_MODE="server")
        assert Path(self.path).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
        self.conn = db.connect(self.path); self.addCleanup(self.conn.close)
        self.cfg = self.app.config
        self.folder = covers.cover_dir(self.cfg)
        rows = self.conn.execute("SELECT id, source, goodreads_book_id, image_url, isbn, isbn13 FROM books ORDER BY id").fetchall()
        self.cand = [r["id"] for r in rows if r["source"] == "dataset" and covers.candidates(r)]
        self.nocand = [r["id"] for r in rows if r["source"] == "dataset" and not covers.candidates(r)]
        self.total = len(rows)

    def cache(self, book_id, status, basis="goodreads_id", source="goodreads", file=""):
        self.conn.execute("INSERT OR REPLACE INTO cover_cache(book_id,status,basis,source,width,height,bytes,file,checked_at) "
                          "VALUES (?,?,?,?,?,?,?,?,?)", (book_id, status, basis, source, 200, 300, 1, file, int(time.time())))
        self.conn.commit()

    def put(self, book_id, data, ext="jpg"):
        name = f"{book_id}.{ext}"; (self.folder / name).write_bytes(data); return name

    def report(self):
        return covers.coverage_report(self.conn, self.cfg)


class ReportBuckets(Base):
    def test_fresh_database_everything_is_unchecked_and_nothing_is_trusted(self):
        r = self.report(); c = r["counts"]
        self.assertEqual(c["unchecked"], len(self.cand)); self.assertEqual(c["no_candidate"], len(self.nocand))
        self.assertEqual((c["passed_checks"], c["downloaded"], c["missing"], c["error"], c["suspect"]), (0, 0, 0, 0, 0))
        self.assertEqual(r["no_trusted_cover"], self.total)                    # a candidate is not a cover
        self.assertEqual(r["pct_of_books"]["no_trusted_cover"], 100.0)

    def test_buckets_add_up_to_the_books_and_each_state_is_counted_once(self):
        a, b, c_, d, e, f, g, h = self.cand[:8]
        self.cache(a, "ok", file=self.put(a, img((10, 20, 30))))               # passes the automated checks
        self.cache(b, "ok", basis="isbn10", source="openlibrary", file=self.put(b, img((60, 70, 80))))
        self.cache(c_, "ok", file="gone.jpg")                                  # row says ok, file is not on disk
        self.cache(d, "ok", file=self.put(d, b"not an image at all"))          # bytes are not a cover image
        same = img((200, 10, 10))
        self.cache(e, "ok", file=self.put(e, same)); self.cache(f, "ok", file=self.put(f, same))   # identical image shared
        self.cache(g, "missing"); self.cache(h, "error")
        r = self.report(); c = r["counts"]
        self.assertEqual((c["passed_checks"], c["suspect"], c["missing"], c["error"]), (2, 4, 1, 1))
        self.assertEqual(r["suspect_reasons"], {"file_missing_on_disk": 1, "not_a_valid_cover_image": 1,
                                                "identical_image_shared_by_several_books": 2})
        self.assertEqual(c["downloaded"], 5)                                   # files really on disk (the lost one is not counted)
        self.assertEqual(c["unchecked"], len(self.cand) - 8)
        self.assertEqual(r["passed_by_source"], {"goodreads/goodreads_id": 1, "openlibrary/isbn10": 1})
        buckets = ("passed_checks", "suspect", "missing", "error", "unchecked", "no_candidate", "not_dataset")
        self.assertEqual(sum(c[k] for k in buckets), c["books"]); self.assertEqual(c["books"], self.total)
        self.assertEqual(r["no_trusted_cover"], self.total - 2)

    def test_percentages_use_stated_denominators(self):
        a, b = self.cand[:2]
        self.cache(a, "ok", file=self.put(a, img((1, 2, 3)))); self.cache(b, "missing")
        r = self.report(); d = r["denominators"]
        self.assertEqual((d["of_books"], d["of_candidates"]), (self.total, len(self.cand)))
        self.assertEqual(r["pct_of_books"]["passed_checks"], round(100 / self.total, 1))
        self.assertEqual(r["pct_of_candidates"]["passed_checks"], round(100 / len(self.cand), 1))
        self.assertEqual(r["pct_of_candidates"]["checked"], round(200 / len(self.cand), 1))
        self.assertEqual(r["pct_of_dataset_books"]["with_candidate"], round(100 * len(self.cand) / d["of_dataset_books"], 1))

    def test_a_cache_row_for_a_book_without_candidate_does_not_count_as_a_cover(self):
        n = self.nocand[0]
        self.cache(n, "ok", file=self.put(n, img((9, 9, 9))))
        self.assertEqual(self.report()["counts"]["passed_checks"], 0)

    def test_synthetic_books_are_their_own_bucket(self):
        s = db.connect(rd._TMP["dir"] / "sample.db")
        try:
            r = covers.coverage_report(s, self.cfg)
        finally:
            s.close()
        self.assertEqual(r["counts"]["not_dataset"], r["counts"]["books"]); self.assertEqual(r["counts"]["passed_checks"], 0)
        self.assertIsNone(r["pct_of_candidates"]["passed_checks"])             # no candidates: no percentage, not 0/0

    def test_report_is_read_only_and_offline(self):
        a = self.cand[0]; self.cache(a, "ok", file=self.put(a, img((5, 5, 5))))
        before = self.conn.execute("SELECT * FROM cover_cache").fetchall(); files = sorted(p.name for p in self.folder.iterdir())
        self.report()
        self.assertEqual(self.conn.execute("SELECT * FROM cover_cache").fetchall(), before)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), files)

    def test_database_without_cover_cache_table(self):
        raw = sqlite3.connect(":memory:"); raw.row_factory = sqlite3.Row
        raw.execute("CREATE TABLE books (id INTEGER, source TEXT, goodreads_book_id INT, image_url TEXT, isbn TEXT, isbn13 TEXT)")
        raw.execute("INSERT INTO books VALUES (1,'dataset',5,'https://images.gr-assets.com/books/1m/5.jpg','','')")
        r = covers.coverage_report(raw, self.cfg)
        self.assertFalse(r["cover_cache_table"]); self.assertEqual(r["counts"]["unchecked"], 1)


class CandidateOnlyReport(unittest.TestCase):
    def test_counts_and_basis(self):
        rows = [{"source": "dataset", "goodreads_book_id": 5, "image_url": "https://images.gr-assets.com/books/1m/5.jpg", "isbn": "0439023483", "isbn13": ""},
                {"source": "dataset", "goodreads_book_id": 6, "image_url": "https://s.gr-assets.com/assets/nophoto/x.png", "isbn": "", "isbn13": ""},
                {"source": "sample", "goodreads_book_id": 7, "image_url": "", "isbn": "0439023483", "isbn13": ""}]
        r = covers.candidate_report(rows)
        self.assertEqual((r["books"], r["dataset_books"], r["with_candidate"], r["without_candidate"]), (3, 2, 1, 1))
        self.assertEqual(r["pct_with_candidate_of_dataset_books"], 50.0)
        self.assertEqual(r["candidate_sources"], {"goodreads_id+isbn10": 1})


class CliReport(Base):
    def run_cli(self, *args, env=None):
        e = dict(os.environ, **(env or {}))
        return subprocess.run([sys.executable, str(ROOT / "manage.py"), "cover-report", *args], capture_output=True, text=True,
                              cwd=str(ROOT), env=e, timeout=120)

    def test_csv_mode_reports_candidates_and_marks_the_rest_not_available(self):
        csv = Path(self.tmp) / "b.csv"
        csv.write_text("book_id,goodreads_book_id,isbn,isbn13,image_url\n"
                       "1,5,439023483,,https://images.gr-assets.com/books/1m/5.jpg\n2,6,,,https://s.gr-assets.com/assets/nophoto/x.png\n", encoding="utf-8")
        r = self.run_cli("--csv", str(csv))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("1 / 2 dataset books = 50.0%", r.stdout); self.assertIn("غير متاح في الفحص المحلي", r.stdout)
        j = json.loads(self.run_cli("--csv", str(csv), "--json").stdout)
        self.assertEqual(j["with_candidate"], 1); self.assertIsNone(j["downloaded"]); self.assertIsNone(j["passed_checks"])

    def test_db_mode_is_read_only_and_prints_the_table(self):
        a = self.cand[0]; self.cache(a, "ok", file=self.put(a, img((3, 3, 3)))); self.conn.close()
        size_before = Path(self.path).read_bytes()
        env = {"HOROOF_DB": str(self.path), "HOROOF_COVER_DIR": str(self.folder), "HOROOF_INSTANCE_DIR": str(self.tmp),
               "HOROOF_DATA_MODE": "auto", "HOROOF_LOG_DIR": str(Path(self.tmp) / "log")}
        r = self.run_cli(env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        for text in ("passed automated checks", "NO trusted cover", "% of candidates", "no visual comparison"):
            self.assertIn(text, r.stdout)
        self.assertEqual(json.loads(self.run_cli("--json", env=env).stdout)["counts"]["passed_checks"], 1)
        self.assertEqual(Path(self.path).read_bytes(), size_before)             # not migrated, not written
        self.conn = db.connect(self.path)

    def test_missing_database_is_refused(self):
        r = self.run_cli(env={"HOROOF_DB": str(Path(self.tmp) / "nope.db"), "HOROOF_INSTANCE_DIR": str(self.tmp)})
        self.assertNotEqual(r.returncode, 0); self.assertIn("refused", r.stderr + r.stdout)


class UnifiedPlaceholder(Base):
    def html(self, lang="ar", url="/books/{}"):
        c = self.app.test_client()
        if lang == "en":
            tok = __import__("re").search(r'name="csrf-token" content="([^"]+)"', c.get("/about").get_data(as_text=True)).group(1)
            c.post("/language", data={"lang": "en", "csrf_token": tok})
        return c

    def test_book_without_cover_shows_the_placeholder_label_everywhere(self):
        n = self.nocand[0]; c = self.app.test_client()
        for url in (f"/books/{n}", "/search?q=" + quote(self.conn.execute("SELECT title FROM books WHERE id=?", (n,)).fetchone()["title"])):
            h = c.get(url).get_data(as_text=True)
            self.assertIn("cover-missing", h, url); self.assertIn('<span class="cover-na">الغلاف غير متاح</span>', h, url)
        h = c.get(f"/books/{n}").get_data(as_text=True)
        self.assertIn("غلاف كتاب", h); self.assertIn("— الغلاف غير متاح", h)        # accessible name says it too

    def test_book_with_a_candidate_has_no_missing_marker_until_the_server_knows_better(self):
        a = self.cand[0]; c = self.app.test_client()
        box = c.get(f"/books/{a}").get_data(as_text=True).split('<div class="detail-body">')[0]
        self.assertIn('class="cover-img"', box); self.assertNotIn("cover-missing", box.split('<span class="cover-na">')[0])
        self.cache(a, "missing")
        box = c.get(f"/books/{a}").get_data(as_text=True).split('<div class="detail-body">')[0]
        self.assertIn("cover-missing", box); self.assertNotIn('class="cover-img"', box)

    def test_english_label(self):
        n = self.nocand[0]; c = self.html("en")
        h = c.get(f"/books/{n}").get_data(as_text=True)
        self.assertIn('<span class="cover-na">Cover not available</span>', h)
        h_visible = __import__("re").sub(r"data-i18n='[^']*'", "", h)          # the JS message table is keyed by Arabic
        self.assertNotIn("الغلاف غير متاح", h_visible); self.assertNotIn("غلاف كتاب", h_visible)
        self.assertIn("— Cover not available", h)

    def test_placeholder_assets_use_no_generated_image_and_script_marks_failures(self):
        css = (ROOT / "horoof/static/css/app.css").read_text(encoding="utf-8")
        self.assertIn(".cover.cover-missing .cover-na{display:block}", css)
        js = (ROOT / "horoof/static/js/app.js").read_text(encoding="utf-8")
        self.assertIn('T("الغلاف غير متاح")', js)
        self.assertNotIn("data:image", css)


if __name__ == "__main__":
    unittest.main()
