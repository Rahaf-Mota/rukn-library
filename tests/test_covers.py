"""Authentic covers: identifier matching, validation, server-side cache, failure handling, routes and rendering.
No test touches the network: sources are replaced by fakes, and every image here is generated TEST data, not a real cover."""
import io
import os
import re
import shutil
import socket
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests
from PIL import Image

from horoof import db
from horoof.config import default_config
from horoof.services import books as books_svc
from horoof.services import covers

from . import test_realdata as rd
from .test_realdata import make_app

ROOT = Path(__file__).resolve().parents[1]


def jpeg(w=200, h=300, fmt="JPEG"):
    buf = io.BytesIO(); Image.new("RGB", (w, h), (30, 80, 120)).save(buf, fmt); return buf.getvalue()


def setUpModule():
    rd.setUpModule()


def tearDownModule():
    rd.tearDownModule()


class Base(unittest.TestCase):
    def setUp(self):
        covers.reset_breaker()
        self.app, self.tmp, self.path = make_app("fixture.db", "real", COVER_MODE="server")
        self.conn = db.connect(self.path)
        self.cfg = self.app.config

    def tearDown(self):
        self.conn.close(); covers.reset_breaker()


class CandidateTests(Base):
    def row(self, i):
        return self.conn.execute("SELECT id, source, goodreads_book_id, image_url, isbn, isbn13 FROM books WHERE id=?", (i,)).fetchone()

    def test_candidates_are_identifier_matched_and_ordered(self):
        c = covers.candidates(self.row(5))      # own goodreads id + ISBN-10 + ISBN-13
        self.assertEqual([x[0] for x in c], ["goodreads_id", "isbn13", "isbn10"])
        self.assertTrue(c[0][2].endswith("/5005.jpg"))
        self.assertIn("/isbn/" + self.row(5)["isbn13"] + "-L.jpg?default=false", c[1][2])
        self.assertTrue(all(u.startswith("https://") for _, _, u in c))

    def test_nophoto_foreign_id_and_non_https_urls_are_not_candidates(self):
        self.assertEqual([x[0] for x in covers.candidates(self.row(2))], ["isbn10"])      # nophoto -> only ISBN route
        self.assertEqual([x[0] for x in covers.candidates(self.row(3))], ["isbn10"])      # another book's id in the URL
        self.assertEqual(covers.candidates(self.row(4)), [])                              # http URL and no ISBN
        self.assertEqual([x[0] for x in covers.candidates(self.row(6))], ["goodreads_id"])  # bad-checksum ISBN dropped at import

    def test_synthetic_books_never_have_candidates(self):
        s = db.connect(rd._TMP["dir"] / "sample.db")
        for r in s.execute("SELECT id, source, goodreads_book_id, image_url, isbn, isbn13 FROM books LIMIT 20"):
            self.assertEqual(covers.candidates(r), [])
        s.close()
        fake = {"source": "sample", "goodreads_book_id": 5, "image_url": "https://images.gr-assets.com/books/1m/5.jpg", "isbn": "0439023483", "isbn13": ""}
        self.assertEqual(covers.candidates(fake), [])


class ValidationTests(unittest.TestCase):
    def test_accepts_real_images_of_book_proportions(self):
        for fmt, ext in (("JPEG", "jpg"), ("PNG", "png"), ("GIF", "gif")):
            self.assertEqual(covers.validate_image(jpeg(fmt=fmt))[:2][0], ext)

    def test_rejects_placeholders_banners_garbage_and_tiny_images(self):
        for data in (jpeg(1, 1), jpeg(40, 60), jpeg(600, 100), jpeg(100, 900), b"<html>not an image</html>", b"", jpeg()[:50]):
            self.assertIsNone(covers.validate_image(data))
        buf = io.BytesIO(); Image.new("RGB", (200, 300)).save(buf, "BMP")
        self.assertIsNone(covers.validate_image(buf.getvalue()))                          # only jpeg/png/gif


class FakeResp:
    def __init__(self, status=200, headers=None, body=b""):
        self.status_code, self.headers, self._b = status, headers or {}, body
    def iter_content(self, n):
        for i in range(0, len(self._b), n):
            yield self._b[i:i + n]


class FakeSession:
    def __init__(self, routes):
        self.routes, self.calls = routes, []
    def get(self, url, **kw):
        self.calls.append(url); self.last_kw = kw
        r = self.routes[url]
        if isinstance(r, Exception):
            raise r
        return r


class FetchTests(unittest.TestCase):
    OL = "https://covers.openlibrary.org/b/isbn/0439023483-L.jpg?default=false"

    def test_follows_redirects_only_between_allowed_hosts(self):
        s = FakeSession({self.OL: FakeResp(302, {"Location": "https://archive.org/download/x.jpg"}),
                         "https://archive.org/download/x.jpg": FakeResp(200, {"Content-Type": "image/jpeg"}, jpeg())})
        self.assertEqual(covers.fetch(self.OL, s), jpeg())
        self.assertFalse(s.last_kw["allow_redirects"])
        evil = FakeSession({self.OL: FakeResp(302, {"Location": "https://evil.example/x.jpg"})})
        with self.assertRaises(covers.Transient):                       # never followed, and kept retryable (not "missing")
            covers.fetch(self.OL, evil)
        self.assertEqual(len(evil.calls), 1)
        plain = FakeSession({self.OL: FakeResp(302, {"Location": "http://archive.org/x.jpg"})})
        with self.assertRaises(covers.Transient):
            covers.fetch(self.OL, plain)
        self.assertIsNone(covers.fetch("http://covers.openlibrary.org/x.jpg", FakeSession({})))       # not https
        self.assertIsNone(covers.fetch("https://covers.openlibrary.org.evil.example/x.jpg", FakeSession({})))

    def test_not_found_is_definitive_but_server_trouble_is_transient(self):
        self.assertIsNone(covers.fetch(self.OL, FakeSession({self.OL: FakeResp(404)})))
        for status in (403, 429, 500, 503):
            with self.assertRaises(covers.Transient):
                covers.fetch(self.OL, FakeSession({self.OL: FakeResp(status)}))
        with self.assertRaises(covers.Transient):
            covers.fetch(self.OL, FakeSession({self.OL: requests.ConnectTimeout()}))

    def test_non_image_and_oversized_responses_are_rejected(self):
        self.assertIsNone(covers.fetch(self.OL, FakeSession({self.OL: FakeResp(200, {"Content-Type": "text/html"}, b"<html>")})))
        big = FakeResp(200, {"Content-Type": "image/jpeg"}, b"0" * (covers.MAX_BYTES + 10))
        self.assertIsNone(covers.fetch(self.OL, FakeSession({self.OL: big})))


class ResolveTests(Base):
    def fetcher(self, plan, calls):
        def f(url):
            calls.append(url)
            for key, val in plan.items():
                if key in url:
                    if isinstance(val, Exception):
                        raise val
                    return val
            return None
        return f

    def test_first_failing_source_falls_through_to_the_isbn_source_and_is_cached(self):
        calls = []
        f = self.fetcher({"gr-assets": None, "isbn/": jpeg()}, calls)
        path, mime = covers.resolve(self.conn, self.cfg, 5, fetcher=f)
        self.assertEqual(mime, "image/jpeg"); self.assertTrue(path.is_file())
        row = self.conn.execute("SELECT * FROM cover_cache WHERE book_id=5").fetchone()
        self.assertEqual((row["status"], row["source"], row["basis"], row["file"]), ("ok", "openlibrary", "isbn13", "5.jpg"))
        self.assertEqual((row["width"], row["height"]), (200, 300))
        n = len(calls)
        self.assertEqual(covers.resolve(self.conn, self.cfg, 5, fetcher=f)[0], path)
        self.assertEqual(len(calls), n)                                                       # served from the cache

    def test_goodreads_cover_is_used_first_when_it_works(self):
        calls = []
        covers.resolve(self.conn, self.cfg, 1, fetcher=self.fetcher({"gr-assets": jpeg()}, calls))
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.conn.execute("SELECT source, basis FROM cover_cache WHERE book_id=1").fetchone()[:], ("goodreads", "goodreads_id"))

    def test_bad_image_bytes_from_a_source_are_never_stored(self):
        calls = []
        self.assertIsNone(covers.resolve(self.conn, self.cfg, 1, fetcher=self.fetcher({"gr-assets": b"junk", "isbn/": jpeg(1, 1)}, calls)))
        self.assertEqual(self.conn.execute("SELECT status, file FROM cover_cache WHERE book_id=1").fetchone()[:], ("missing", ""))
        self.assertEqual(list(Path(self.cfg["COVER_DIR"]).glob("1.*")), [])

    def test_missing_is_cached_for_a_long_time_and_not_requested_again(self):
        calls = []
        f = self.fetcher({}, calls)
        self.assertIsNone(covers.resolve(self.conn, self.cfg, 1, fetcher=f))
        n = len(calls); self.assertGreater(n, 0)
        self.assertIsNone(covers.resolve(self.conn, self.cfg, 1, fetcher=f)); self.assertEqual(len(calls), n)
        later = time.time() + covers.TTL_MISSING + 5                                          # after the TTL it is re-checked
        covers.resolve(self.conn, self.cfg, 1, fetcher=f, now=later); self.assertGreater(len(calls), n)

    def test_network_trouble_is_an_error_not_missing_and_is_retried_soon(self):
        calls = []
        f = self.fetcher({"": covers.Transient("timeout")}, calls)
        self.assertIsNone(covers.resolve(self.conn, self.cfg, 1, fetcher=f))
        self.assertEqual(self.conn.execute("SELECT status FROM cover_cache WHERE book_id=1").fetchone()[0], "error")
        n = len(calls)
        covers.resolve(self.conn, self.cfg, 1, fetcher=f); self.assertEqual(len(calls), n)    # not hammered within the TTL
        ok = self.fetcher({"": jpeg()}, [])
        self.assertIsNotNone(covers.resolve(self.conn, self.cfg, 1, fetcher=ok, now=time.time() + covers.TTL_ERROR + 5))
        self.assertEqual(self.conn.execute("SELECT status FROM cover_cache WHERE book_id=1").fetchone()[0], "ok")

    def test_circuit_breaker_stops_requests_when_a_source_is_down(self):
        calls = []
        f = self.fetcher({"": covers.Transient("down")}, calls)
        for bid in (1, 5, 8, 9, 10, 13):
            covers.resolve(self.conn, self.cfg, bid, fetcher=f)
        after_open = len(calls)
        covers.resolve(self.conn, self.cfg, 14, fetcher=f)
        self.assertEqual(len(calls), after_open)                                              # breaker is open: no outbound request
        self.assertLess(after_open, 6 * 3)

    def test_books_without_candidates_or_unknown_ids_make_no_requests(self):
        calls = []
        f = self.fetcher({"": jpeg()}, calls)
        self.assertIsNone(covers.resolve(self.conn, self.cfg, 4, fetcher=f))
        self.assertIsNone(covers.resolve(self.conn, self.cfg, 99999, fetcher=f))
        self.assertEqual(calls, [])

    def test_cache_row_whose_file_vanished_is_fetched_again(self):
        f = self.fetcher({"": jpeg()}, [])
        p, _ = covers.resolve(self.conn, self.cfg, 1, fetcher=f); p.unlink()
        self.assertTrue(covers.resolve(self.conn, self.cfg, 1, fetcher=f)[0].is_file())

    def test_a_downloaded_cover_never_overwrites_book_metadata(self):
        before = [tuple(r) for r in self.conn.execute("SELECT * FROM books ORDER BY id")]
        covers.resolve(self.conn, self.cfg, 1, fetcher=self.fetcher({"": jpeg()}, []))
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT * FROM books ORDER BY id")], before)


class RouteAndRenderTests(Base):
    def test_route_serves_verified_cover_with_cache_headers_and_404s_otherwise(self):
        c = self.app.test_client()
        with mock.patch.object(covers, "fetch", lambda url: jpeg()):
            r = c.get("/covers/1")
        self.assertEqual((r.status_code, r.mimetype), (200, "image/jpeg"))
        self.assertIn("max-age=604800", r.headers["Cache-Control"]); self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(Image.open(io.BytesIO(r.data)).size, (200, 300))
        etag = r.headers["ETag"]
        self.assertEqual(c.get("/covers/1", headers={"If-None-Match": etag}).status_code, 304)
        with mock.patch.object(covers, "fetch", lambda url: self.fail("must not hit the network")):
            self.assertEqual(c.get("/covers/1").status_code, 200)                              # second hit comes from the cache
            self.assertEqual(c.get("/covers/4").status_code, 404)                              # no identifier-matched source
            self.assertEqual(c.get("/covers/99999").status_code, 404)
            self.assertEqual(c.get("/covers/abc").status_code, 404)

    def test_unreachable_source_gives_404_so_the_placeholder_stays_and_site_works(self):
        c = self.app.test_client()
        def boom(url):
            raise covers.Transient("no network")
        with mock.patch.object(covers, "fetch", boom):
            self.assertEqual(c.get("/covers/1").status_code, 404)
        for url in ("/", "/search?q=fixture", "/books/1", "/recommendations", "/api/recommendations?mine=0"):
            self.assertEqual(c.get(url).status_code, 200, url)

    def test_pages_hide_the_img_for_known_missing_covers_and_show_the_source_when_verified(self):
        c = self.app.test_client()
        with mock.patch.object(covers, "fetch", lambda url: jpeg() if "isbn/" in url else None):
            self.assertEqual(c.get("/covers/5").status_code, 200)
            self.assertEqual(c.get("/covers/1").status_code, 200)                              # goodreads answers None -> falls to ISBN
        with mock.patch.object(covers, "fetch", lambda url: None):
            self.assertEqual(c.get("/covers/8").status_code, 404)                              # nobody has it
        html8 = c.get("/books/8").get_data(as_text=True).split('<div class="detail-body">')[0]
        self.assertNotIn('class="cover-img"', html8); self.assertNotIn("data-cover-note hidden", html8)
        self.assertIn("الغلاف غير متاح", html8)
        html5 = c.get("/books/5").get_data(as_text=True)
        self.assertIn('src="/covers/5"', html5); self.assertIn("Open Library (مطابقة ISBN-13)", html5)
        search = c.get("/search?q=fixture").get_data(as_text=True)
        self.assertNotIn('src="/covers/8"', search)                                            # known-missing: no <img>, placeholder only
        self.assertIn('src="/covers/5"', search) if 5 in [int(x) for x in re.findall(r'href="/books/(\d+)"', search)] else None

    def test_every_card_surface_uses_the_same_cover_path(self):
        c = self.app.test_client()
        html = c.get("/").get_data(as_text=True)
        self.assertRegex(html, r'<img class="cover-img" src="/covers/\d+"')
        data = c.get("/api/recommendations?mine=0").get_json()
        for item in data["results"]:
            self.assertIn(item.get("cover_url"), (None, f"/covers/{item['id']}")) if "cover_url" in item else None
        rec = c.get("/recommendations").get_data(as_text=True)
        self.assertEqual(c.get("/recommendations").status_code, 200)
        self.assertNotIn("images.gr-assets.com", html + rec)                                     # never hotlinks from visitors' browsers
        self.assertNotIn("openlibrary.org", html + rec)

    def test_card_building_does_not_query_per_book(self):
        ids = list(range(1, 13)); queries = []
        self.conn.set_trace_callback(queries.append)
        books_svc.cards_for(self.conn, ids, None)
        covers_q = [q for q in queries if "cover_cache" in q]
        self.assertEqual(len(covers_q), 1)

    def test_admin_summary_counts(self):
        covers.verify_many(self.conn, self.cfg, [1, 2, 4, 5], sleep=0, fetcher=lambda url: jpeg() if "isbn/" in url else None)
        s = covers.summary(self.conn)
        self.assertEqual((s["ok"], s["error"], s["missing"]), (3, 0, 0))       # book 4 has no candidate and is not counted
        self.assertEqual(s["with_candidate"], sum(1 for r in self.conn.execute("SELECT * FROM books") if covers.has_candidates(r)))
        self.assertEqual(s["unchecked"], s["with_candidate"] - 3)


class BatchVerificationTests(Base):
    """manage.py verify-covers: resumable batches, retryable failures, honest counts."""
    def jpg_for_isbn(self, url):
        return jpeg() if "isbn/" in url else None

    def test_batches_are_resumable_and_skip_settled_books_and_books_without_a_source(self):
        all_ids = covers.pending_ids(self.conn)
        no_src = [r["id"] for r in self.conn.execute("SELECT * FROM books") if not covers.has_candidates(r)]
        self.assertTrue(no_src); self.assertTrue(set(no_src).isdisjoint(all_ids))        # they never occupy a batch slot
        seen = []
        for _ in range(10):
            batch = covers.pending_ids(self.conn, limit=7)
            if not batch:
                break
            out = covers.verify_many(self.conn, self.cfg, batch, sleep=0, fetcher=self.jpg_for_isbn)
            self.assertEqual(out["ok"] + out["missing"] + out["error"], len(batch)); self.assertFalse(out["aborted"])
            seen += batch
        self.assertEqual(sorted(seen), sorted(all_ids)); self.assertEqual(len(seen), len(set(seen)))   # each book exactly once
        self.assertEqual(covers.pending_ids(self.conn), [])

    def test_errors_are_always_retried_missing_only_on_request_ok_never(self):
        a, b, c = covers.pending_ids(self.conn)[:3]
        covers.verify_many(self.conn, self.cfg, [a], sleep=0, fetcher=lambda u: jpeg())                 # ok
        covers.verify_many(self.conn, self.cfg, [b], sleep=0, fetcher=lambda u: None)                   # missing
        def down(u):
            raise covers.Transient("down")
        covers.verify_many(self.conn, self.cfg, [c], sleep=0, fetcher=down)                             # error
        covers.reset_breaker()
        st = lambda i: self.conn.execute("SELECT status FROM cover_cache WHERE book_id=?", (i,)).fetchone()[0]
        self.assertEqual((st(a), st(b), st(c)), ("ok", "missing", "error"))
        pend = covers.pending_ids(self.conn)
        self.assertIn(c, pend); self.assertNotIn(a, pend); self.assertNotIn(b, pend)
        pend2 = covers.pending_ids(self.conn, recheck_missing=True)
        self.assertIn(b, pend2); self.assertNotIn(a, pend2)
        out = covers.verify_many(self.conn, self.cfg, [c], sleep=0, fetcher=lambda u: jpeg())           # retried at once (no 15-minute wait)
        self.assertEqual(out["ok"], 1); self.assertEqual(st(c), "ok")

    def test_unreachable_sources_abort_the_run_without_recording_anything_as_missing(self):
        def down(u):
            raise covers.Transient("offline")
        ids = covers.pending_ids(self.conn, limit=12)
        out = covers.verify_many(self.conn, self.cfg, ids, sleep=0, fetcher=down)
        self.assertTrue(out["aborted"]); self.assertGreater(out["skipped_breaker"], 0)
        self.assertEqual(out["ok"] + out["missing"], 0)
        statuses = {r[0] for r in self.conn.execute("SELECT status FROM cover_cache")}
        self.assertEqual(statuses, {"error"})
        s = covers.summary(self.conn)
        self.assertEqual((s["ok"], s["missing"]), (0, 0)); self.assertGreater(s["error"], 0)
        covers.reset_breaker()
        self.assertEqual(len(covers.pending_ids(self.conn)), s["with_candidate"])                      # every book is still pending

    def test_verified_means_fetched_validated_and_tied_to_the_books_own_identifier(self):
        fetched = {}
        def f(url):
            fetched[url] = fetched.get(url, 0) + 1
            return jpeg() if "isbn/" in url else b"not an image"                                         # goodreads gives junk
        ids = covers.pending_ids(self.conn)
        covers.verify_many(self.conn, self.cfg, ids, sleep=0, fetcher=f)
        rows = self.conn.execute("SELECT c.*, b.goodreads_book_id gid, b.isbn, b.isbn13 FROM cover_cache c JOIN books b ON b.id=c.book_id WHERE c.status='ok'").fetchall()
        self.assertGreater(len(rows), 10)
        for r in rows:
            self.assertEqual(r["source"], "openlibrary")                                                 # junk bytes were NOT accepted
            self.assertEqual(r["file"], f"{r['book_id']}.jpg")
            self.assertTrue((Path(self.cfg["COVER_DIR"]) / r["file"]).is_file())
            self.assertEqual(covers.validate_image((Path(self.cfg["COVER_DIR"]) / r["file"]).read_bytes())[2:], (r["width"], r["height"]))
            ident = r["isbn13"] if r["basis"] == "isbn13" else r["isbn"]
            self.assertTrue(ident and any(f"/isbn/{ident}-L.jpg" in u for u in fetched))                 # the identifier it claims is the book's own
        self.assertFalse(any(r["status"] == "ok" and not r["file"] for r in self.conn.execute("SELECT * FROM cover_cache")))

    def test_shared_identical_images_are_reported_as_possible_placeholders(self):
        covers.verify_many(self.conn, self.cfg, covers.pending_ids(self.conn, limit=6), sleep=0, fetcher=lambda u: jpeg())
        sh = covers.shared_images(self.cfg)
        self.assertEqual((sh["groups"], sh["books"], sh["largest"]), (1, 6, 6))


class CommandLineTests(unittest.TestCase):
    """The real command (manage.main) on temporary database copies; the network is replaced by a fake."""
    @classmethod
    def setUpClass(cls):
        import importlib, sys
        sys.path.insert(0, str(ROOT))
        cls.manage = importlib.import_module("manage")

    def setUp(self):
        covers.reset_breaker()
        self.tmp = Path(tempfile.mkdtemp(dir=rd._TMP["dir"]))
        shutil.copy(rd._TMP["dir"] / "fixture.db", self.tmp / "real.db")
        shutil.copy(rd._TMP["dir"] / "sample.db", self.tmp / "demo.db")

    def run_cmd(self, db_name, *args, mode="auto", fetch=None, cover_mode="server"):
        env = {"HOROOF_DB": str(self.tmp / db_name), "HOROOF_DATA_MODE": mode}
        if cover_mode is not None:
            env["HOROOF_COVER_MODE"] = cover_mode
        import contextlib
        buf = io.StringIO()
        with mock.patch.dict("os.environ", env), contextlib.redirect_stdout(buf), mock.patch.object(covers, "fetch", fetch or (lambda u: jpeg())):
            if cover_mode is None:
                os.environ.pop("HOROOF_COVER_MODE", None)                # the default (hotlink); patch.dict restores the environment
            try:
                self.manage.main(["verify-covers", *args])
                code = 0
            except SystemExit as e:
                code = e.code
        return code, buf.getvalue()

    def books_snapshot(self, name):
        c = sqlite3.connect(self.tmp / name)
        try:
            return c.execute("SELECT group_concat(id||'|'||title||'|'||authors||'|'||image_url||'|'||isbn||'|'||isbn13||'|'||COALESCE(goodreads_book_id,'')) FROM (SELECT * FROM books ORDER BY id)").fetchone()[0]
        finally:
            c.close()

    def test_uses_the_configured_real_database_and_its_own_cover_folder_and_never_edits_books(self):
        before = self.books_snapshot("real.db")
        code, out = self.run_cmd("real.db", "--limit", "5", "--sleep", "0", mode="real")
        self.assertEqual(code, 0)
        self.assertIn(str((self.tmp / "real.db").resolve()), out); self.assertIn(str((self.tmp / "real_covers").resolve()), out)
        self.assertEqual(len(list((self.tmp / "real_covers").glob("*.jpg"))), 5)
        self.assertEqual(self.books_snapshot("real.db"), before)                                         # book metadata untouched
        self.assertFalse((self.tmp / "demo_covers").exists())
        self.assertIn("still to check", out)
        code2, out2 = self.run_cmd("real.db", "--limit", "5", "--sleep", "0", mode="real")               # resumes with the NEXT books
        self.assertEqual(len(list((self.tmp / "real_covers").glob("*.jpg"))), 10)

    def test_default_mode_refuses_network_verification_and_touches_nothing(self):
        """Default (hotlink) and 'off': no fetch, no socket, no database opened, no cover folder; the message names the explicit choice."""
        def boom(u):
            raise AssertionError("fetch attempted")
        def no_socket(*a, **k):
            raise AssertionError("network attempted")
        snap = {p.name: p.stat().st_mtime_ns for p in self.tmp.iterdir()}
        for cm in (None, "hotlink", "off"):
            with mock.patch.dict("os.environ", {}, clear=False), mock.patch.object(socket.socket, "connect", no_socket), \
                 mock.patch.object(covers, "verify_many", boom), mock.patch.object(covers, "resolve", boom):
                code, out = self.run_cmd("real.db", "--limit", "5", "--sleep", "0", mode="real", fetch=boom, cover_mode=cm)
            self.assertIn("refused", str(code), cm); self.assertIn("HOROOF_COVER_MODE=server", str(code), cm)
            self.assertEqual(out, "", cm)                                                # it stopped before printing the database path
        self.assertEqual({p.name: p.stat().st_mtime_ns for p in self.tmp.iterdir()}, snap)   # nothing created or modified
        self.assertFalse((self.tmp / "real_covers").exists())

    def test_report_makes_no_network_calls(self):
        def boom(u):
            raise AssertionError("network used")
        for cm in (None, "server"):                                                       # --report is offline in every mode
            code, out = self.run_cmd("real.db", "--report", fetch=boom, cover_mode=cm)
            self.assertEqual(code, 0); self.assertIn("with_candidate", out)

    def test_refuses_the_demo_database_a_mismatched_mode_and_a_missing_file(self):
        code, out = self.run_cmd("demo.db", "--limit", "3")
        self.assertIn("refused", str(code)); self.assertFalse((self.tmp / "demo_covers").exists())
        code, _ = self.run_cmd("real.db", mode="demo")
        self.assertIn("refused", str(code))
        code, _ = self.run_cmd("absent.db")
        self.assertIn("refused", str(code)); self.assertFalse((self.tmp / "absent.db").exists())        # no empty database is created

    def test_offline_run_exits_nonzero_and_leaves_everything_retryable(self):
        def down(u):
            raise covers.Transient("offline")
        code, out = self.run_cmd("real.db", "--limit", "20", "--sleep", "0", fetch=down)
        self.assertEqual(code, 2); self.assertIn("nothing was marked as missing", out)
        c = sqlite3.connect(self.tmp / "real.db")
        self.assertEqual({r[0] for r in c.execute("SELECT status FROM cover_cache")}, {"error"}); c.close()
        covers.reset_breaker()
        code, out = self.run_cmd("real.db", "--limit", "20", "--sleep", "0")                              # the network is back: same command continues
        self.assertEqual(code, 0)
        c = sqlite3.connect(self.tmp / "real.db")
        self.assertGreater(c.execute("SELECT COUNT(*) FROM cover_cache WHERE status='ok'").fetchone()[0], 10); c.close()


class AdminCoverCardTests(Base):
    def test_admin_dashboard_shows_the_real_verification_counts_and_the_identifier_caveat(self):
        from horoof.services import users as users_svc
        users_svc.create_user(self.conn, "boss", "boss@example.com", "Boss", "Adm1nPass!x", is_admin=True)
        covers.verify_many(self.conn, self.cfg, covers.pending_ids(self.conn, limit=8), sleep=0, fetcher=lambda u: jpeg())
        def down(u):
            raise covers.Transient("x")
        covers.verify_many(self.conn, self.cfg, covers.pending_ids(self.conn, limit=1), sleep=0, fetcher=down)
        covers.reset_breaker()
        s = covers.summary(self.conn)
        self.assertEqual((s["ok"], s["error"]), (8, 1))
        c = self.app.test_client()
        tok = re.search(r'name="csrf-token" content="([^"]+)"', c.get("/about").get_data(as_text=True)).group(1)
        c.post("/login", data={"identifier": "boss", "password": "Adm1nPass!x", "csrf_token": tok})
        html = c.get("/admin/").get_data(as_text=True)
        from horoof.ml.textutil import ar_digits
        card = html.split("الأغلفة (فحص من الخادم)")[1].split("</li>")[0]
        for label, n in (("جُلبت وصُحِّحت صورتها وحُفظت", 8), ("تعذّر الوصول للمصدر (يُعاد لاحقًا)", 1), ("كتب لها مصدر مطابق بالمعرّف", s["with_candidate"]),
                         ("لم تُفحص بعد", s["unchecked"])):
            self.assertRegex(card, re.escape(label) + r"\s*<b>" + str(ar_digits(str(n))) + "</b>")
        self.assertIn("لا تعني تأكيد أنها الطبعة نفسها", card)
        self.assertIn("UTC", card)
        self.assertNotIn(str(self.tmp), html)


class ConfigTests(unittest.TestCase):
    def test_cover_folder_follows_the_database(self):
        import os
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in ("HOROOF_DB", "HOROOF_COVER_DIR"):
                os.environ.pop(k, None)
            self.assertEqual(Path(default_config()["COVER_DIR"]), ROOT / "instance" / "covers")
            os.environ["HOROOF_DB"] = "/x/y/real.db"
            self.assertTrue(default_config()["COVER_DIR"].endswith("/x/y/real_covers"))
            os.environ["HOROOF_COVER_DIR"] = "/z"
            self.assertEqual(default_config()["COVER_DIR"], "/z")


@unittest.skipUnless((ROOT / "instance/real/horoof.db").exists(), "real database not present")
class RealCoverCandidateTests(unittest.TestCase):
    def test_real_candidate_counts_match_the_audit_and_every_candidate_is_identifier_based(self):
        c = sqlite3.connect(f"file:{ROOT / 'instance/real/horoof.db'}?mode=ro", uri=True); c.row_factory = sqlite3.Row
        n = {"goodreads_id": 0, "isbn13": 0, "isbn10": 0}; with_any = 0
        for r in c.execute("SELECT id, source, goodreads_book_id, image_url, isbn, isbn13 FROM books"):
            cand = covers.candidates(r); with_any += bool(cand)
            for basis, _, url in cand:
                n[basis] += 1
                self.assertTrue(url.startswith("https://"))
                if basis == "goodreads_id":
                    self.assertTrue(url.endswith(f"/{r['goodreads_book_id']}.jpg"))
                else:
                    self.assertIn(f"/isbn/{r['isbn13'] if basis == 'isbn13' else r['isbn']}-L.jpg", url)
        c.close()
        self.assertEqual(n["goodreads_id"], 6668)
        self.assertEqual(n["isbn10"], 9277); self.assertEqual(n["isbn13"], 957)
        self.assertEqual(with_any, 9881)                      # 119 books have no authentic cover source


if __name__ == "__main__":
    unittest.main()
