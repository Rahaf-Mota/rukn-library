"""cover-job: planning, dump indexing (+resume), polite fetching (retry/backoff/no repeat), verification, tiers, report.
Isolation: every job runs in a temp work directory; books come from generated CSV rows; the dumps are tiny generated files;
images are generated TEST pictures drawn here (never real covers); the provider is a fake (no network). Sockets are blocked
except loopback (the resumable-download test talks to a local throw-away server). The application database is never opened."""
import gzip
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw, ImageFont

from horoof.services import coverjob as cj

ROOT = Path(__file__).resolve().parents[1]
_real_connect = socket.socket.connect


def _guard(self, addr, *a, **k):
    host = addr[0] if isinstance(addr, tuple) else str(addr)
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network access attempted: {addr}")
    return _real_connect(self, addr, *a, **k)


def isbn10(core9: str) -> str:
    s = sum((10 - i) * int(c) for i, c in enumerate(core9)); chk = (11 - s % 11) % 11
    return core9 + ("X" if chk == 10 else str(chk))


def isbn13(core12: str) -> str:
    s = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core12)); return core12 + str((10 - s % 10) % 10)


def picture(*lines, size=(400, 600)):
    im = Image.new("RGB", size, (20, 30, 60)); d = ImageDraw.Draw(im); y = 120
    for text, fs, col in lines:
        d.text((30, y), text, font=ImageFont.load_default(size=fs), fill=col); y += fs * 2 + 20
    buf = io.BytesIO(); im.save(buf, "JPEG", quality=92); return buf.getvalue()


HAVE_OCR = False
try:
    import pytesseract
    pytesseract.get_tesseract_version(); HAVE_OCR = True
except Exception:
    pass

I = {n: isbn10(f"1{n:08d}") for n in range(1, 20)}


def books():
    rows = []
    def add(gid, title, authors, i10="", i13=""):
        rows.append({"gid": gid, "csv_book_id": gid, "title": title, "authors": authors, "isbn": i10, "isbn13": i13})
    add(1, "The Hunger Games (The Hunger Games, #1)", "Suzanne Collins", I[1])       # A: record + picture agree
    add(2, "Harry Potter and the Sorcerer's Stone", "J.K. Rowling", I[2])             # C: record title disagrees
    add(3, "Quiet Lakes", "Carol Pen", I[3])                                          # B: record lists no author
    add(4, "Conflict Book", "Dan Dee", I[4], isbn13("978100000099"))                  # C: ISBN-10 / ISBN-13 conflict
    add(5, "No Identifier", "Eve Free")                                               # D: nothing to link on
    add(6, "Edition Without Cover", "Fay Gone", I[6])                                 # D: edition has no cover
    add(7, "Not In The Dump", "Gus Away", I[7])                                       # D
    add(8, "Twin One", "Ann Author", I[8])                                            # C: identical picture as 9
    add(9, "Twin Two", "Ann Author", I[9])
    add(10, "Zebra Handbook", "Bob Writer", I[10])                                    # B: picture text does not confirm
    add(11, "Quiet Lakes Again", "Carol Pen", I[11])                                  # A
    return rows


def edition(key, isbns, covers, title, authors):
    rec = {"key": key, "title": title, "isbn_10": [i for i in isbns if len(i) == 10], "isbn_13": [i for i in isbns if len(i) == 13],
           "covers": covers, "authors": [{"key": a} for a in authors]}
    return f"/type/edition\t{key}\t1\t2020-01-01T00:00:00\t{json.dumps(rec)}\n"


def write_dumps(tmp: Path, extra_noise=0):
    ed = tmp / "editions.txt.gz"
    with gzip.open(ed, "wt", encoding="utf-8") as fh:
        fh.write("/type/work\t/works/OL1W\t1\t2020\t{\"title\": \"x\"}\n")
        fh.write("/type/edition\t/books/OLBAD\t1\t2020\t{not json " + f'"isbn_10": ["{I[1]}"]' + "\n")      # malformed line is skipped
        fh.write(edition("/books/OL1M", [I[1]], [-1, 101], "The Hunger Games", ["/authors/OL1A"]))
        fh.write(edition("/books/OL2M", [I[2]], [102], "Harry Potter and the Philosopher's Stone", ["/authors/OL2A"]))
        fh.write(edition("/books/OL3M", [I[3]], [103], "Quiet Lakes", []))
        fh.write(edition("/books/OL4M", [I[4]], [104], "Conflict Book", ["/authors/OL4A"]))
        fh.write(edition("/books/OL6M", [I[6]], [], "Edition Without Cover", ["/authors/OL6A"]))
        fh.write(edition("/books/OL8M", [I[8]], [108], "Twin One", ["/authors/OL8A"]))
        fh.write(edition("/books/OL9M", [I[9]], [109], "Twin Two", ["/authors/OL8A"]))
        fh.write(edition("/books/OL10M", [I[10]], [110], "Zebra Handbook", ["/authors/OL10A"]))
        fh.write(edition("/books/OL11M", [I[11]], [111], "Quiet Lakes Again", ["/authors/OL11A"]))
        fh.write(edition("/books/OLX", [isbn10("199999999")], [999], "Somebody Else", ["/authors/OL1A"]))        # not our ISBN
        for n in range(extra_noise):
            fh.write(edition(f"/books/OLN{n}", [isbn10(f"2{n:08d}")], [5000 + n], f"Noise {n}", []))
    au = tmp / "authors.txt.gz"
    names = {"OL1A": "Suzanne Collins", "OL2A": "J. K. Rowling", "OL4A": "Dan Dee", "OL6A": "Fay Gone", "OL8A": "Ann Author",
             "OL10A": "Bob Writer", "OL11A": "Carol Pen"}
    with gzip.open(au, "wt", encoding="utf-8") as fh:
        for k, n in names.items():
            fh.write(f"/type/author\t/authors/{k}\t1\t2020\t{json.dumps({'name': n})}\n")
    return ed, au


PICS = {
    101: picture(("THE HUNGER", 44, (240, 240, 240)), ("GAMES", 44, (240, 240, 240)), ("Suzanne Collins", 30, (240, 200, 60))),
    102: picture(("HARRY POTTER", 40, (240, 240, 240)), ("J.K. Rowling", 30, (240, 200, 60))),
    103: picture(("QUIET LAKES", 44, (240, 240, 240)), ("Carol Pen", 30, (240, 200, 60))),
    104: picture(("CONFLICT BOOK", 40, (240, 240, 240)), ("Dan Dee", 30, (240, 200, 60))),
    108: picture(("TWIN ONE", 44, (240, 240, 240))),
    110: picture(("ZEBRA QUILTING", 40, (240, 240, 240)), ("Mary Someone", 30, (240, 200, 60))),         # different words than the book
    111: picture(("QUIET LAKES", 44, (240, 240, 240)), ("AGAIN", 44, (240, 240, 240)), ("Carol Pen", 30, (240, 200, 60))),
}
PICS[109] = PICS[108]                                                                                     # identical bytes


class FakeProvider:
    def __init__(self, script=None):
        self.calls = []; self.script = script or {}; self.requests = 0

    def fetch(self, cover_id):
        self.calls.append(cover_id); self.requests += 1
        q = self.script.get(cover_id)
        if q:
            return q.pop(0)
        if cover_id in PICS:
            return cj.FetchResult("ok", PICS[cover_id], 200)
        return cj.FetchResult("gone", http_status=404)


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Base(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(socket.socket, "connect", _guard); p.start(); self.addCleanup(p.stop)
        self.tmp = Path(tempfile.mkdtemp(prefix="horoof_cj_")); self.addCleanup(shutil.rmtree, self.tmp, True)
        self.clock = Clock()
        self.cfg = cj.JobConfig(work_dir=self.tmp / "work", clock=self.clock, sleep=self.clock.sleep, backoff_base=60, request_interval=1.0)
        self.ed, self.au = write_dumps(self.tmp)

    def run_job(self, provider=None, **kw):
        kw.setdefault("ocr_func", None)
        return cj.run_job(self.cfg, books(), self.ed, self.au, provider, log=lambda *_: None, **kw)

    def ledger(self):
        return cj.Ledger(self.cfg.work_dir)

    def tiers(self):
        led = self.ledger()
        try:
            return {r["gid"]: (r["tier"], r["reason"]) for r in led.conn.execute("SELECT gid, tier, reason FROM book")}
        finally:
            led.close()


class Identifiers(unittest.TestCase):
    def test_isbn13_is_derived_deterministically_from_a_valid_isbn10(self):
        self.assertEqual(cj.isbn10_to_13("0439023483"), "9780439023481")
        self.assertEqual(cj.isbn10_to_13("080442957X"), "9780804429573")
        self.assertEqual(cj.isbn10_to_13(""), ""); self.assertEqual(cj.isbn10_to_13("12345"), "")

    def test_conflicting_isbn10_and_isbn13_are_flagged_and_matching_ones_are_not(self):
        ok = cj.book_identifiers("439023483", "9780439023481")           # the CSV lost the leading zero; the 13 agrees
        self.assertEqual((ok["isbn10"], ok["conflict"], ok["isbn13_derived"]), ("0439023483", False, ""))
        bad = cj.book_identifiers("0439023483", "9781000000009")
        self.assertTrue(bad["conflict"]); self.assertEqual(bad["isbn13_derived"], "9780439023481")
        only10 = cj.book_identifiers("0439023483", None)
        self.assertEqual((only10["isbn13"], only10["isbn13_derived"], only10["conflict"]), ("", "9780439023481", False))

    def test_title_and_author_agreement_rules(self):
        self.assertTrue(cj.titles_agree("The Hunger Games (The Hunger Games, #1)", "The Hunger Games"))
        self.assertTrue(cj.titles_agree("Dune", "Dune: Deluxe Edition"))
        self.assertTrue(cj.titles_agree("The Lord of the Rings", "Lord of the Rings, The Fellowship"))
        self.assertFalse(cj.titles_agree("Harry Potter and the Sorcerer's Stone", "Harry Potter and the Philosopher's Stone"))
        self.assertFalse(cj.titles_agree("Dune", "Emma")); self.assertFalse(cj.titles_agree("", "Emma"))
        self.assertTrue(cj.authors_agree("Suzanne Collins", ["Collins, Suzanne"]) is True)
        self.assertTrue(cj.authors_agree("J.K. Rowling, Mary GrandPré (Illustrator)", ["J. K. Rowling"]))
        self.assertIs(cj.authors_agree("Suzanne Collins", ["Someone Else"]), False)
        self.assertIsNone(cj.authors_agree("Suzanne Collins", []))                 # unknown is never agreement


class PlanAndIndex(Base):
    def test_plan_is_idempotent_and_never_loses_later_state(self):
        self.run_job(phases=("plan",)); self.run_job(phases=("plan",))
        led = self.ledger()
        try:
            self.assertEqual(led.conn.execute("SELECT COUNT(*) n FROM book").fetchone()["n"], 11)
            led.conn.execute("UPDATE book SET tier='A' WHERE gid=1"); led.conn.commit()
        finally:
            led.close()
        self.run_job(phases=("plan",))
        led = self.ledger()
        try:
            self.assertEqual(led.conn.execute("SELECT tier FROM book WHERE gid=1").fetchone()["tier"], "A")
        finally:
            led.close()

    def test_index_keeps_only_editions_with_our_isbns_and_names_authors(self):
        self.run_job(phases=("plan", "index"))
        led = self.ledger()
        try:
            eds = {r["isbn"]: r for r in led.conn.execute("SELECT * FROM edition")}
            self.assertEqual(set(eds), {I[n] for n in (1, 2, 3, 4, 6, 8, 9, 10, 11)})        # not the unrelated edition, not the bad line
            self.assertEqual(json.loads(eds[I[1]]["cover_ids"]), [101])                      # -1 (removed cover) dropped
            self.assertEqual(json.loads(eds[I[1]]["author_names"]), ["Suzanne Collins"])
            self.assertEqual(json.loads(eds[I[3]]["author_names"]), [])
            cands = led.conn.execute("SELECT gid, cover_id, isbn FROM candidate ORDER BY gid").fetchall()
            self.assertEqual([c["gid"] for c in cands], [1, 2, 3, 4, 8, 9, 10, 11])          # no candidate for 5, 6 (no cover), 7
            self.assertTrue(all(c["isbn"] in (I[c["gid"]],) for c in cands))                 # every candidate hangs on the book's own ISBN
        finally:
            led.close()

    def test_a_cover_is_never_linked_by_title_alone(self):
        rows = books(); rows[6]["title"] = "Twin One"                                         # book 7 shares a title with an edition, not an ISBN
        cj.run_job(self.cfg, rows, self.ed, self.au, None, phases=("plan", "index"), log=lambda *_: None)
        led = self.ledger()
        try:
            self.assertEqual(led.conn.execute("SELECT COUNT(*) n FROM candidate WHERE gid=7").fetchone()["n"], 0)
        finally:
            led.close()

    def test_interrupted_index_resumes_and_gives_the_same_result(self):
        ed, _ = write_dumps(self.tmp, extra_noise=40)
        self.cfg.checkpoint_lines = 10
        led = self.ledger(); cj.phase_plan(led, self.cfg, books())
        r = cj.phase_index(led, self.cfg, ed, None, stop_after_lines=25)
        self.assertIn("stopped_at", r); self.assertEqual(led.step("index_editions")["state"], "partial")
        partial = led.conn.execute("SELECT COUNT(*) n FROM edition").fetchone()["n"]
        cj.phase_index(led, self.cfg, ed, self.au)
        resumed = sorted(tuple(r) for r in led.conn.execute("SELECT isbn, edition_key, cover_ids FROM edition"))
        led.close()
        shutil.rmtree(self.cfg.work_dir)
        led = self.ledger(); cj.phase_plan(led, self.cfg, books()); cj.phase_index(led, self.cfg, ed, self.au)
        fresh = sorted(tuple(r) for r in led.conn.execute("SELECT isbn, edition_key, cover_ids FROM edition")); led.close()
        self.assertEqual(resumed, fresh); self.assertLessEqual(partial, len(fresh))

    def test_unexpected_dump_format_stops_instead_of_producing_nothing(self):
        bad = self.tmp / "bad.txt.gz"
        with gzip.open(bad, "wt") as fh:
            for n in range(2100):
                fh.write(f'/type/edition\t/books/OL{n}M\t1\t2020\t{{"title": "x{n}"}}\n')
        led = self.ledger(); cj.phase_plan(led, self.cfg, books())
        with self.assertRaises(cj.JobError):
            cj.phase_index(led, self.cfg, bad)
        led.close()


class Fetching(Base):
    def prepare(self):
        self.run_job(phases=("plan", "index"))
        return self.ledger()

    def test_transient_errors_back_off_then_succeed_and_nothing_is_marked_missing(self):
        T = cj.FetchResult
        prov = FakeProvider({101: [T("transient", http_status=503, error="HTTP 503"), T("transient", error="Timeout")]})
        led = self.prepare()
        r1 = cj.phase_fetch(led, self.cfg, prov)
        row = led.conn.execute("SELECT state, attempts, next_try_at FROM candidate WHERE cover_id=101").fetchone()
        self.assertEqual((row["state"], row["attempts"]), ("pending", 1)); self.assertEqual(row["next_try_at"], self.clock() + 60)
        self.assertEqual(r1["transient"], 1)
        self.assertEqual(cj.phase_fetch(led, self.cfg, prov)["not_due"], 1)                    # not due yet: not asked again
        self.clock.t += 61
        cj.phase_fetch(led, self.cfg, prov)
        row = led.conn.execute("SELECT state, attempts, next_try_at FROM candidate WHERE cover_id=101").fetchone()
        self.assertEqual(row["attempts"], 2); self.assertEqual(row["next_try_at"], self.clock() + 120)       # doubled
        self.clock.t += 121
        cj.phase_fetch(led, self.cfg, prov)
        self.assertEqual(led.conn.execute("SELECT state FROM candidate WHERE cover_id=101").fetchone()["state"], "downloaded")
        led.close()

    def test_retry_after_is_honoured_and_attempts_are_capped(self):
        T = cj.FetchResult
        self.cfg.max_attempts = 2
        prov = FakeProvider({101: [T("transient", http_status=429, retry_after=900), T("transient", error="Timeout")]})
        led = self.prepare()
        cj.phase_fetch(led, self.cfg, prov)
        self.assertEqual(led.conn.execute("SELECT next_try_at FROM candidate WHERE cover_id=101").fetchone()["next_try_at"], self.clock() + 900)
        self.clock.t += 901
        r = cj.phase_fetch(led, self.cfg, prov)
        self.assertEqual(r["exhausted"], 1)
        self.assertEqual(led.conn.execute("SELECT state FROM candidate WHERE cover_id=101").fetchone()["state"], "exhausted")
        led.close()

    def test_permanent_answers_are_final_and_completed_work_is_never_repeated(self):
        prov = FakeProvider({103: [cj.FetchResult("gone", http_status=404)]})
        led = self.prepare()
        r = cj.phase_fetch(led, self.cfg, prov)
        self.assertEqual(r["gone"], 1)
        n_first = len(prov.calls)
        again = cj.phase_fetch(led, self.cfg, prov)                                            # second pass: nothing is pending
        self.assertEqual(len(prov.calls), n_first); self.assertEqual(sum(again[k] for k in ("downloaded", "gone", "invalid", "transient")), 0)
        led.close()
        self.run_job(prov); self.run_job(prov)                                                  # whole job again, twice
        self.assertEqual(len(prov.calls), n_first)

    def test_one_cover_id_is_downloaded_once_even_for_two_books(self):
        rows = books(); rows[4].update(isbn=I[1])                                               # book 5 now shares book 1's ISBN
        cj.run_job(self.cfg, rows, self.ed, self.au, None, phases=("plan", "index"), log=lambda *_: None)
        prov = FakeProvider(); led = self.ledger()
        r = cj.phase_fetch(led, self.cfg, prov)
        self.assertEqual(prov.calls.count(101), 1); self.assertEqual(r["reused"], 1); led.close()

    def test_file_names_are_content_hashes_and_unique_bytes_are_stored_once(self):
        prov = FakeProvider(); led = self.prepare(); cj.phase_fetch(led, self.cfg, prov)
        rows = led.conn.execute("SELECT sha256, file FROM candidate WHERE state='downloaded'").fetchall()
        self.assertTrue(all((self.cfg.work_dir / r["file"]).is_file() and r["sha256"] in r["file"] for r in rows))
        self.assertEqual(len({r["file"] for r in rows}), len(rows) - 1)                         # twins 108/109 are one file
        self.assertFalse(list((self.cfg.work_dir / "images").rglob("*.part")))
        led.close()

    def test_metadata_skips_unusable_ids_without_asking_the_provider(self):
        prov = FakeProvider(); led = self.prepare()
        r = cj.phase_fetch(led, self.cfg, prov, metadata={101: (10, 10), 103: (300, 450)})
        self.assertEqual(r["skipped_by_metadata"], 1); self.assertNotIn(101, prov.calls); self.assertIn(103, prov.calls)
        led.close()

    def test_time_budget_stops_cleanly_and_a_rerun_finishes(self):
        led = self.prepare()
        class Slow(FakeProvider):
            def fetch(s, cid):
                self.clock.t += 10; return super().fetch(cid)
        prov = Slow()
        r = cj.phase_fetch(led, self.cfg, prov, max_seconds=25)
        self.assertTrue(r["stopped_by_budget"]); done = len(prov.calls)
        cj.phase_fetch(led, self.cfg, prov)
        self.assertEqual(len(prov.calls), len(set(prov.calls))); self.assertGreater(len(prov.calls), done)
        led.close()


class HttpProvider(unittest.TestCase):
    class Resp:
        def __init__(self, code, headers=None, body=b""):
            self.status_code, self.headers, self.body = code, headers or {}, body
        def iter_content(self, n):
            yield self.body

    class Session:
        def __init__(self, responses):
            self.responses, self.seen = list(responses), []
        def get(self, url, **kw):
            self.seen.append((url, kw)); return self.responses.pop(0)

    def setUp(self):
        self.clock = Clock(); self.cfg = cj.JobConfig(work_dir=Path("."), clock=self.clock, sleep=self.clock.sleep)

    def test_contact_is_required_and_goes_into_the_user_agent(self):
        with self.assertRaises(cj.JobError):
            cj.HttpCoverProvider(self.cfg, "")
        s = self.Session([self.Resp(200, {"Content-Type": "image/jpeg"}, PICS[101])])
        p = cj.HttpCoverProvider(self.cfg, "me@example.org", s)
        self.assertEqual(p.fetch(101).status, "ok")
        url, kw = s.seen[0]
        self.assertTrue(url.startswith("https://covers.openlibrary.org/b/id/101-L.jpg")); self.assertIn("me@example.org", kw["headers"]["User-Agent"])

    def test_status_mapping_and_retry_after(self):
        S, R = self.Session, self.Resp
        s = S([R(404), R(429, {"Retry-After": "120"}), R(503), R(403), R(200, {"Content-Type": "text/html"}, b"x"), R(500)])
        p = cj.HttpCoverProvider(self.cfg, "me@example.org", s)
        got = [p.fetch(i) for i in range(6)]
        self.assertEqual([g.status for g in got], ["gone", "transient", "transient", "transient", "invalid", "transient"])
        self.assertEqual(got[1].retry_after, 120.0)

    def test_requests_are_spaced_by_the_minimum_interval(self):
        s = self.Session([self.Resp(404), self.Resp(404), self.Resp(404)])
        p = cj.HttpCoverProvider(self.cfg, "me@example.org", s); t0 = self.clock()
        for i in range(3):
            p.fetch(i)
        self.assertGreaterEqual(self.clock() - t0, 2 * self.cfg.request_interval)

    def test_redirects_are_followed_only_to_allowed_hosts(self):
        R = self.Resp
        good = self.Session([R(302, {"Location": "https://ia800000.us.archive.org/x.jpg"}), R(200, {"Content-Type": "image/jpeg"}, PICS[101])])
        self.assertEqual(cj.HttpCoverProvider(self.cfg, "a@b.c", good).fetch(1).status, "ok")
        bad = self.Session([R(302, {"Location": "https://evil.example/x.jpg"})])
        res = cj.HttpCoverProvider(self.cfg, "a@b.c", bad).fetch(1)
        self.assertEqual(res.status, "transient"); self.assertEqual(len(bad.seen), 1)
        self.assertFalse(cj.HttpCoverProvider.host_ok("http://covers.openlibrary.org/x"))
        self.assertFalse(cj.HttpCoverProvider.host_ok("https://covers.openlibrary.org.evil.example/x"))

    def test_oversized_download_is_refused(self):
        self.cfg.max_image_bytes = 100
        s = self.Session([self.Resp(200, {"Content-Type": "image/jpeg"}, b"x" * 500)])
        self.assertEqual(cj.HttpCoverProvider(self.cfg, "a@b.c", s).fetch(1).status, "invalid")


@unittest.skipUnless(HAVE_OCR, "tesseract is not installed")
class VerifyAndDecide(Base):
    def full(self):
        prov = FakeProvider()
        res = cj.run_job(self.cfg, books(), self.ed, self.au, prov, log=lambda *_: None)
        return prov, res

    def test_tiers_of_the_whole_scenario(self):
        _, res = self.full()
        t = self.tiers()
        self.assertEqual(t[1], ("A", "record_and_picture_text_agree"))
        self.assertEqual(t[11], ("A", "record_and_picture_text_agree"))
        self.assertEqual(t[2], ("C", "record_title_disagrees"))
        self.assertEqual(t[3], ("B", "record_has_no_author_names"))
        self.assertEqual(t[4], ("C", "isbn10_isbn13_conflict"))
        self.assertEqual(t[5], ("D", "no_identifier"))
        self.assertEqual(t[6][0], "D"); self.assertEqual(t[7][0], "D")
        self.assertEqual((t[8][0], t[9][0]), ("C", "C")); self.assertEqual(t[8][1], "identical_image_used_by_several_books")
        self.assertEqual(t[10], ("B", "ocr_text_does_not_confirm"))

    def test_report_numbers_use_explicit_denominators_and_add_up(self):
        _, res = self.full(); rep = res["report"]
        self.assertEqual(rep["books"], 11); self.assertEqual(sum(rep["tiers"].values()), 11)
        self.assertEqual(rep["tiers"], {"A": 2, "B": 2, "C": 4, "D": 3})
        self.assertEqual(rep["shown_on_site"], 2); self.assertEqual(rep["hidden_or_placeholder"], 9)
        self.assertEqual(rep["pct_of_books"]["A"], round(100 * 2 / 11, 1))
        self.assertEqual(rep["books_with_open_library_candidate"], 8); self.assertEqual(rep["books_with_downloaded_image"], 8)
        self.assertEqual(rep["undecided_books"], 0)
        self.assertIn("NOT a visual confirmation", rep["note"])
        self.assertTrue((self.cfg.work_dir / "report.json").is_file())
        rq = (self.cfg.work_dir / "review" / "review_queue.csv").read_text(encoding="utf-8")
        for gid in ("2", "4", "8", "9", "3", "10"):
            self.assertIn(f"\n{gid},", rq)
        self.assertNotIn("\n1,", rq)                                                            # confirmed A is not in the queue
        self.assertTrue((self.cfg.work_dir / "review" / "index.html").is_file())
        self.assertEqual(rep["audit_sample_rows"], 2)

    def test_second_run_repeats_no_download_no_ocr_and_changes_no_decision(self):
        prov, _ = self.full(); first = self.tiers(); calls = len(prov.calls)
        with mock.patch.object(cj, "ocr_words", side_effect=AssertionError("OCR repeated")):
            res = cj.run_job(self.cfg, books(), self.ed, self.au, prov, log=lambda *_: None)
        self.assertEqual(len(prov.calls), calls); self.assertEqual(self.tiers(), first)
        self.assertEqual(res["verify"]["verified"], 0)

    def test_interrupted_job_continues_without_repeating_finished_downloads(self):
        calls = []
        class Boom(FakeProvider):
            def fetch(s, cid):
                calls.append(cid)
                if len(calls) == 4:
                    raise KeyboardInterrupt
                return super().fetch(cid)
        res = cj.run_job(self.cfg, books(), self.ed, self.au, Boom(), log=lambda *_: None)
        self.assertTrue(res.get("interrupted"))
        before = list(calls)
        prov = FakeProvider(); cj.run_job(self.cfg, books(), self.ed, self.au, prov, log=lambda *_: None)
        self.assertEqual(set(prov.calls) & set(before[:3]), set())                              # the three finished ones are not asked again
        self.assertEqual(self.tiers()[1][0], "A")


class DecisionRules(unittest.TestCase):
    base = dict(technical_ok=1, shared_with=1, title_agree=1, author_agree=1, ocr_done=1, ocr_pass=1)

    def d(self, book_conflict=0, **kw):
        c = dict(self.base); c.update(kw); return cj.decide_candidate({"conflict": book_conflict}, c)

    def test_every_rule(self):
        self.assertEqual(self.d()[0], "A")
        self.assertEqual(self.d(ocr_done=0), ("B", "ocr_not_run"))                              # OCR unavailable can never give A
        self.assertEqual(self.d(ocr_pass=0)[0], "B")
        self.assertEqual(self.d(author_agree=None)[0], "B")
        self.assertEqual(self.d(author_agree=0)[0], "C"); self.assertEqual(self.d(title_agree=0)[0], "C")
        self.assertEqual(self.d(shared_with=3)[0], "C"); self.assertEqual(self.d(technical_ok=0)[0], "C")
        self.assertEqual(self.d(book_conflict=1)[0], "C")


class Operations(Base):
    def test_only_one_job_at_a_time_and_stale_locks_are_taken_over(self):
        self.cfg.work_dir.mkdir(parents=True)
        with cj.Lock(self.cfg.work_dir):
            with self.assertRaises(cj.JobError):
                cj.run_job(self.cfg, books(), None, None, None, phases=("plan",), log=lambda *_: None)
        (self.cfg.work_dir / ".lock").write_text("99999999")                                    # a pid that does not exist
        cj.run_job(self.cfg, books(), None, None, None, phases=("plan",), log=lambda *_: None)
        self.assertFalse((self.cfg.work_dir / ".lock").exists())

    def test_path_guards(self):
        with self.assertRaises(cj.JobError):
            cj.check_paths(ROOT / "instance" / "x", None, ROOT)
        with self.assertRaises(cj.JobError):
            cj.check_paths(self.tmp / "w", ROOT / "instance" / "real" / "horoof.db", ROOT)
        with self.assertRaises(cj.JobError):
            cj.check_paths(self.tmp / "w", self.tmp / "horoof.db", ROOT)
        cj.check_paths(self.tmp / "w", self.tmp / "copy.db", ROOT)

    def test_books_database_is_read_only(self):
        path = self.tmp / "copy.db"
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, source TEXT, goodreads_book_id INT, title TEXT, authors TEXT, isbn TEXT, isbn13 TEXT)")
        c.execute("INSERT INTO books VALUES (1,'dataset',5,'T','A','0439023483','')"); c.execute("INSERT INTO books VALUES (2,'sample',6,'S','B','','')")
        c.commit(); c.close(); before = path.read_bytes()
        rows = cj.load_books_db_readonly(path)
        self.assertEqual([r["gid"] for r in rows], [5]); self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(sqlite3.OperationalError):
            ro = sqlite3.connect(f"file:{path}?mode=ro", uri=True); ro.execute("INSERT INTO books VALUES (3,'dataset',7,'','','','')")

    def test_without_a_provider_nothing_is_downloaded_and_the_job_says_what_is_pending(self):
        res = cj.run_job(self.cfg, books(), self.ed, self.au, None, ocr_func=None, log=lambda *_: None)
        self.assertEqual(res["fetch"]["pending_left"], 8); self.assertEqual(res["report"]["undecided_books"], 8)
        self.assertEqual(res["report"]["tiers"]["A"], 0)
        self.assertEqual(list((self.cfg.work_dir / "images").rglob("*.*")), [])


class ResumableDownload(unittest.TestCase):
    def test_range_resume_completes_and_verifies_the_size(self):
        payload = os.urandom(300_000); hits = []
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                rng = self.headers.get("Range", "bytes=0-"); start = int(rng.split("=")[1].split("-")[0]); hits.append(start)
                body = payload[start:]
                self.send_response(206 if start else 200)
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{len(payload)-1}/{len(payload)}")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        tmp = Path(tempfile.mkdtemp(prefix="horoof_dl_")); self.addCleanup(shutil.rmtree, tmp, True)
        dest = tmp / "d.gz"; (tmp / "d.gz.part").write_bytes(payload[:100_000])               # an earlier, interrupted download
        with mock.patch.object(socket.socket, "connect", _guard):
            r = cj.download_resumable(f"http://127.0.0.1:{srv.server_port}/f", dest, allow_hosts=("127.0.0.1",), allow_http=True)
            again = cj.download_resumable(f"http://127.0.0.1:{srv.server_port}/f", dest, allow_hosts=("127.0.0.1",), allow_http=True)
        self.assertEqual(r["status"], "downloaded"); self.assertEqual(dest.read_bytes(), payload)
        self.assertEqual(hits, [100_000]); self.assertEqual(again["status"], "already_complete")

    def test_hosts_outside_the_allow_list_are_refused(self):
        with self.assertRaises(cj.JobError):
            cj.download_resumable("https://evil.example/x.gz", Path(tempfile.mkdtemp()) / "x.gz", session=mock.Mock())


class Cli(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "manage.py"), "cover-job", *args], capture_output=True, text=True, cwd=str(ROOT), timeout=120)

    def test_refusals_and_offline_run(self):
        tmp = Path(tempfile.mkdtemp(prefix="horoof_cli_")); self.addCleanup(shutil.rmtree, tmp, True)
        r = self.run_cli("run", "--work-dir", str(ROOT / "instance" / "cj"))
        self.assertNotEqual(r.returncode, 0); self.assertIn("instance", r.stderr + r.stdout)
        r = self.run_cli("download-dumps", "--work-dir", str(tmp / "w"))
        self.assertNotEqual(r.returncode, 0); self.assertIn("--network", r.stderr + r.stdout)
        csvp = tmp / "b.csv"
        csvp.write_text("book_id,goodreads_book_id,isbn,isbn13,authors,title\n1,5,439023483,,Suzanne Collins,The Hunger Games\n2,6,,,A B,No Isbn\n", encoding="utf-8")
        r = self.run_cli("run", "--work-dir", str(tmp / "w"), "--books-csv", str(csvp), "--network")
        self.assertNotEqual(r.returncode, 0); self.assertIn("--contact", r.stderr + r.stdout)
        r = self.run_cli("run", "--work-dir", str(tmp / "w"), "--books-csv", str(csvp), "--skip-ocr")
        self.assertEqual(r.returncode, 0, r.stderr); self.assertIn("tier D", r.stdout); self.assertTrue((tmp / "w" / "ledger.sqlite").is_file())
        r = self.run_cli("status", "--work-dir", str(tmp / "w"))
        self.assertEqual(r.returncode, 0); self.assertIn("books: 2", r.stdout)


if __name__ == "__main__":
    unittest.main()
