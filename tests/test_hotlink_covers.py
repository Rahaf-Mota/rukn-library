"""Hotlink cover mode (default), the cover manifest, alternative (AI-generated) covers and the cover-job record mode.
Isolation: temp databases/dirs only; sockets to anything but loopback are refused; no picture is downloaded or generated
(the 'alternative cover' files here are tiny test images drawn in the test, with a made-up provenance record)."""
import gzip
import io
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from horoof import db
from horoof.services import altcovers, covermanifest, coverjob as cj, covers
from . import test_realdata as rd
from .test_realdata import make_app
from . import test_coverjob as tcj

ROOT = Path(__file__).resolve().parents[1]
AR_LABEL = "غلاف بديل مولّد بالذكاء الاصطناعي — الغلاف الأصلي غير متاح"
EN_LABEL = "AI-generated alternative cover — original cover unavailable"
_real_connect = socket.socket.connect


def _refuse(self, addr, *a, **k):
    host = addr[0] if isinstance(addr, tuple) else str(addr)
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise AssertionError(f"network access attempted: {addr}")
    return _real_connect(self, addr, *a, **k)


def setUpModule():
    rd.setUpModule()


def tearDownModule():
    rd.tearDownModule()


def entry(cid=101, **kw):
    d = {"cover_id": cid, "edition_key": "/books/OL1M", "isbn": "0439023483", "tier": "A", "image_checked": False}
    d.update(kw); return d


def write_manifest(path, entries):
    Path(path).write_text(json.dumps({"version": 1, "entries": entries}), encoding="utf-8")


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="horoof_mf_")); self.addCleanup(shutil.rmtree, self.tmp, True)
        self.p = self.tmp / "m.json"

    def test_url_builder_is_strict(self):
        self.assertEqual(covermanifest.cover_url(7, "M"), "https://covers.openlibrary.org/b/id/7-M.jpg?default=false")
        self.assertTrue(covermanifest.cover_url(7, "L").endswith("7-L.jpg?default=false"))
        for cid, size in ((0, "M"), (-1, "M"), ("7", "M"), (True, "M"), (7.0, "M"), (10 ** 10, "M"), (7, "XL"), (7, "m")):
            with self.assertRaises(ValueError, msg=(cid, size)):
                covermanifest.cover_url(cid, size)

    def test_edition_url_accepts_only_edition_keys(self):
        self.assertEqual(covermanifest.edition_url("/books/OL123M"), "https://openlibrary.org/books/OL123M")
        for bad in ("/books/OL1M/../x", "javascript:alert(1)", "https://evil/books/OL1M", "/works/OL1W", "", None, 5):
            self.assertIsNone(covermanifest.edition_url(bad), bad)

    def test_only_tier_a_with_sane_cover_id_is_loaded(self):
        write_manifest(self.p, {"1": entry(5), "2": entry(6, tier="B"), "3": entry(7, tier="C"), "4": entry(-3), "5": entry("9"),
                                "6": entry(True), "7": "junk", "8": entry(8, edition_key="javascript:x"), "x": entry(9)})
        got = covermanifest.load(self.p)
        self.assertEqual(sorted(got), [1, 8])
        self.assertEqual(got[1]["cover_id"], 5); self.assertFalse(got[1]["image_checked"])
        self.assertIsNone(got[8]["edition_key"])                       # a bad key is dropped, the cover id (valid) is kept

    def test_missing_corrupt_or_foreign_version_files_give_nothing(self):
        self.assertEqual(covermanifest.load(self.tmp / "nope.json"), {})
        self.p.write_text("{not json", encoding="utf-8"); self.assertEqual(covermanifest.load(self.p), {})
        self.p.write_text(json.dumps({"version": 99, "entries": {"1": entry()}}), encoding="utf-8"); self.assertEqual(covermanifest.load(self.p), {})

    def test_changes_are_picked_up_without_restart(self):
        write_manifest(self.p, {"1": entry(5)}); self.assertEqual(list(covermanifest.load(self.p)), [1])
        write_manifest(self.p, {"1": entry(5), "2": entry(6), "3": entry(7)}); self.assertEqual(sorted(covermanifest.load(self.p)), [1, 2, 3])


class AltCoverPickTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="horoof_alt_")); self.addCleanup(shutil.rmtree, self.d, True)

    def put(self, names, prov=True, model="test-model"):
        files = {}
        for n in names:
            Image.new("RGB", (8, 12), (10, 20, 30)).save(self.d / n, "WEBP"); files[n] = {"model": model, "created": "2026-01-01"}
        if prov:
            (self.d / "provenance.json").write_text(json.dumps({"files": files}), encoding="utf-8")

    def test_genre_and_mood_choice(self):
        self.assertEqual(altcovers.pick_genre(["fiction", "fantasy"]), "fantasy")
        self.assertEqual(altcovers.pick_genre(["fiction", "classics"]), "fiction")
        self.assertEqual(altcovers.pick_genre([]), "general")
        self.assertEqual(altcovers.pick_mood({"relax": 0.1, "skill": 0.14}), "general")
        self.assertEqual(altcovers.pick_mood({"relax": 0.2, "skill": 0.5}), "skill")
        self.assertEqual(altcovers.pick_mood({}), "general")

    def test_chain_falls_back_to_the_general_bucket_last(self):
        ch = altcovers.chain("fantasy", "adventure")
        self.assertEqual(ch[0], ("fantasy", "adventure")); self.assertEqual(ch[-1], ("general", "general"))
        self.assertEqual(altcovers.chain("no-such-genre", "general"), [("general", "general")])

    def test_no_files_or_no_provenance_means_no_alternative(self):
        self.assertIsNone(altcovers.pick(["fantasy"], {}, 1, self.d))
        self.put(["general__general__0.webp"], prov=False)
        self.assertIsNone(altcovers.pick(["fantasy"], {}, 1, self.d))
        self.put(["general__general__0.webp"], model="")                       # provenance without a model does not count
        self.assertIsNone(altcovers.pick(["fantasy"], {}, 1, self.d))
        self.assertEqual(altcovers.available(self.d / "missing"), set())

    def test_provenance_entry_without_a_file_is_ignored(self):
        self.put(["general__general__0.webp"])
        doc = json.loads((self.d / "provenance.json").read_text())
        doc["files"]["fantasy__general__0.webp"] = {"model": "m", "created": "c"}
        (self.d / "provenance.json").write_text(json.dumps(doc))
        self.assertEqual(altcovers.available(self.d), {"general__general__0.webp"})

    def test_most_specific_bucket_wins_and_variant_is_stable_per_book(self):
        self.put(["general__general__0.webp", "fantasy__general__0.webp", "fantasy__general__1.webp"])
        a = altcovers.pick(["fantasy"], {}, 10, self.d); b = altcovers.pick(["fantasy"], {}, 10, self.d)
        self.assertEqual(a, b); self.assertTrue(a["file"].startswith("fantasy__general__"))
        self.assertEqual({altcovers.pick(["fantasy"], {}, k, self.d)["variant"] for k in range(4)}, {0, 1})
        self.assertEqual(altcovers.pick(["poetry"], {}, 3, self.d)["file"], "general__general__0.webp")

    def test_design_file_matches_the_plan(self):
        doc = json.loads((ROOT / "horoof/altcover_buckets.json").read_text(encoding="utf-8"))
        self.assertEqual(doc["variants"], 3); self.assertEqual(doc["images_to_generate"], doc["buckets"] * 3)
        self.assertEqual(len(doc["pairs"]) + len(doc["genres"]) + len(doc["moods"]) + 1, doc["buckets"])      # pairs + genre-only + mood-only + general


class HotlinkWebBase(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(socket.socket, "connect", _refuse); p.start(); self.addCleanup(p.stop)
        covers.reset_breaker(); self.addCleanup(covers.reset_breaker)
        self.alt = Path(tempfile.mkdtemp(prefix="horoof_altdir_")); self.addCleanup(shutil.rmtree, self.alt, True)
        self.mf = Path(tempfile.mkdtemp(prefix="horoof_mfdir_")); self.addCleanup(shutil.rmtree, self.mf, True)
        self.manifest = self.mf / "manifest.json"
        self.app, self.tmp, self.path = make_app("fixture.db", "real", COVER_MANIFEST=str(self.manifest), ALT_COVER_DIR=str(self.alt))
        assert Path(self.path).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
        self.conn = db.connect(self.path); self.addCleanup(self.conn.close)
        self.rows = self.conn.execute("SELECT id, goodreads_book_id FROM books WHERE source='dataset' AND goodreads_book_id IS NOT NULL ORDER BY id").fetchall()
        self.orig, self.other = self.rows[0], self.rows[1]
        self.c = self.app.test_client()

    def put_alt(self, name="general__general__0.webp"):
        Image.new("RGB", (8, 12), (10, 20, 30)).save(self.alt / name, "WEBP")
        (self.alt / "provenance.json").write_text(json.dumps({"files": {name: {"model": "test-model", "created": "2026-01-01"}}}), encoding="utf-8")

    def lang(self, lang):
        tok = re.search(r'name="csrf-token" content="([^"]+)"', self.c.get("/about").get_data(as_text=True)).group(1)
        self.c.post("/language", data={"lang": lang, "csrf_token": tok})

    @staticmethod
    def header(h):
        return h.split('<div class="detail-body">')[0]


class HotlinkOriginalTests(HotlinkWebBase):
    def test_default_mode_is_hotlink(self):
        self.assertEqual(self.app.config["COVER_MODE"], "hotlink")

    def test_manifest_cover_is_shown_from_open_library_with_no_referrer(self):
        write_manifest(self.manifest, {str(self.orig["goodreads_book_id"]): entry(4242)})
        h = self.c.get(f"/books/{self.orig['id']}").get_data(as_text=True)
        box = self.header(h)
        self.assertIn("https://covers.openlibrary.org/b/id/4242-L.jpg?default=false", box)
        self.assertIn('referrerpolicy="no-referrer"', box); self.assertIn('loading="lazy"', box)
        self.assertIn("https://openlibrary.org/books/OL1M", h)
        self.assertNotIn("cover-missing", box); self.assertNotIn("cover-ai", box)
        self.assertRegex(box, r"data-cover-note hidden")                       # the 'unavailable' note is hidden when a cover is shown
        home = self.c.get("/search?q=" + self.conn.execute("SELECT title FROM books WHERE id=?", (self.orig["id"],)).fetchone()["title"]).get_data(as_text=True)
        self.assertIn("4242-M.jpg?default=false", home)

    def test_picture_is_never_claimed_to_be_checked(self):
        write_manifest(self.manifest, {str(self.orig["goodreads_book_id"]): entry(4242)})
        h = self.c.get(f"/books/{self.orig['id']}").get_data(as_text=True)
        self.assertIn("لم تُفحص الصورة نفسها", h)
        self.lang("en")
        e = re.sub(r"data-i18n='[^']*'", "", self.c.get(f"/books/{self.orig['id']}").get_data(as_text=True))
        self.assertRegex(e, r"(?i)picture itself was not checked|image itself was not checked")

    def test_books_not_in_the_manifest_get_no_original(self):
        write_manifest(self.manifest, {str(self.orig["goodreads_book_id"]): entry(4242)})
        box = self.header(self.c.get(f"/books/{self.other['id']}").get_data(as_text=True))
        self.assertNotIn("openlibrary.org/b/id", box); self.assertIn("cover-missing", box)

    def test_legacy_server_route_is_closed_and_makes_no_request(self):
        with mock.patch.object(covers, "fetch", lambda url: self.fail("no server-side image fetching in hotlink mode")), \
             mock.patch.object(covers, "resolve", lambda *a, **k: self.fail("resolve must not run")):
            for n in (self.orig["id"], self.other["id"], 99999):
                self.assertEqual(self.c.get(f"/covers/{n}").status_code, 404)
            for url in ("/", "/search?q=fixture", f"/books/{self.orig['id']}", "/recommendations"):
                self.assertEqual(self.c.get(url).status_code, 200, url)

    def test_csp_allows_the_cover_host_only_in_hotlink_mode(self):
        csp = self.c.get("/").headers["Content-Security-Policy"]
        img = re.search(r"img-src([^;]*)", csp).group(1)
        self.assertIn("https://covers.openlibrary.org", img)
        self.assertEqual(img.split(), ["'self'", "data:", "https://covers.openlibrary.org", "https://*.mzstatic.com",
                                       "https://books.google.com", "https://i.ytimg.com"])      # exactly these hosts (Open Library + the library's Apple/Google covers + YouTube thumbnails); no archive.org
        self.assertNotIn("archive.org", csp)
        app2, _, _ = make_app("fixture.db", "real", COVER_MODE="server")
        img2 = re.search(r"img-src([^;]*)", app2.test_client().get("/").headers["Content-Security-Policy"]).group(1)
        self.assertNotIn("openlibrary", img2)
        app3, _, _ = make_app("fixture.db", "real", COVER_MODE="off")
        self.assertEqual(app3.test_client().get(f"/covers/{self.orig['id']}").status_code, 404)

    def test_off_mode_shows_no_original_even_with_a_manifest(self):
        write_manifest(self.manifest, {str(self.orig["goodreads_book_id"]): entry(4242)})
        app, _, _ = make_app("fixture.db", "real", COVER_MODE="off", COVER_MANIFEST=str(self.manifest), ALT_COVER_DIR=str(self.alt))
        self.assertNotIn("openlibrary.org/b/id", app.test_client().get(f"/books/{self.orig['id']}").get_data(as_text=True))

    def test_bad_cover_mode_is_refused(self):
        from horoof import config
        with mock.patch.dict("os.environ", {"HOROOF_COVER_MODE": "nonsense"}):
            with self.assertRaises(Exception):
                config.cover_mode()

    def test_client_script_falls_back_when_the_image_fails(self):
        js = (ROOT / "horoof/static/js/app.js").read_text(encoding="utf-8")
        self.assertIn("cover-generated", js); self.assertIn("cover-ai", js); self.assertIn("cover-missing", js)


class AlternativeCoverTests(HotlinkWebBase):
    def test_no_files_means_no_label_and_no_claim(self):
        h = self.c.get(f"/books/{self.other['id']}").get_data(as_text=True)
        self.assertNotIn(AR_LABEL, h); self.assertNotIn("cover-generated", h); self.assertIn("cover-missing", self.header(h))

    def test_alternative_is_shown_with_the_exact_arabic_label_and_live_text(self):
        self.put_alt(); n = self.other["id"]
        h = self.c.get(f"/books/{n}").get_data(as_text=True); box = self.header(h)
        self.assertIn(AR_LABEL, box); self.assertIn("cover-generated", box); self.assertIn("/alt-covers/general__general__0.webp", box)
        title = self.conn.execute("SELECT title, authors FROM books WHERE id=?", (n,)).fetchone()
        self.assertIn('<span class="cover-title">', box); self.assertIn("cover-author", box)       # title/author stay live text, not part of the picture
        self.assertNotIn("cover-missing", box)
        self.assertIn(AR_LABEL, self.c.get("/search?q=" + title["title"]).get_data(as_text=True))

    def test_english_label(self):
        self.put_alt(); self.lang("en")
        h = self.c.get(f"/books/{self.other['id']}").get_data(as_text=True)
        self.assertIn(EN_LABEL, h)
        self.assertNotIn(AR_LABEL, re.sub(r"data-i18n='[^']*'", "", h))

    def test_an_original_always_wins_over_an_alternative(self):
        self.put_alt(); write_manifest(self.manifest, {str(self.orig["goodreads_book_id"]): entry(4242)})
        box = self.header(self.c.get(f"/books/{self.orig['id']}").get_data(as_text=True))
        self.assertIn("4242-L.jpg", box); self.assertNotIn(AR_LABEL, box); self.assertNotIn("cover-generated", box)

    def test_route_serves_only_listed_files_with_provenance(self):
        self.put_alt()
        r = self.c.get("/alt-covers/general__general__0.webp")
        self.assertEqual((r.status_code, r.mimetype), (200, "image/webp")); self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        (self.alt / "poetry__general__0.webp").write_bytes(b"RIFFxxxxWEBP")                         # file without provenance
        for bad in ("poetry__general__0.webp", "provenance.json", "../horoof.db", "..%2F..%2Fapp.py", "nothing.webp", "general__general__0.png"):
            self.assertEqual(self.c.get("/alt-covers/" + bad).status_code, 404, bad)

    def test_off_mode_still_labels_an_alternative_honestly(self):
        self.put_alt()
        app, _, _ = make_app("fixture.db", "real", COVER_MODE="off", ALT_COVER_DIR=str(self.alt))
        self.assertIn(AR_LABEL, app.test_client().get(f"/books/{self.other['id']}").get_data(as_text=True))


class PrivacyAboutTests(HotlinkWebBase):
    def test_arabic_and_english_privacy_text(self):
        h = self.c.get("/about").get_data(as_text=True)
        self.assertIn("الخصوصية والصور الخارجية", h); self.assertIn("Open Library", h)
        self.lang("en")
        e = re.sub(r"data-i18n='[^']*'", "", self.c.get("/about").get_data(as_text=True))
        self.assertIn("Privacy and external images", e)
        self.assertRegex(e, r"(?i)browser"); self.assertNotIn("الخصوصية والصور الخارجية", e)


# ============================== cover-job record mode ===============================================================
class RecordBase(tcj.Base):
    def setUp(self):
        super().setUp()
        self.cfg.mode = "record"
        self.meta = {101: (400, 600), 102: (400, 600), 103: (400, 600), 104: (400, 600), 108: (400, 600), 109: (400, 600),
                     110: (400, 600), 111: (400, 600)}

    def go(self, meta="default", **kw):
        return self.run_job(None, metadata=self.meta if meta == "default" else meta, **kw)


class RecordModeTests(RecordBase):
    def test_tiers_come_from_record_evidence_only(self):
        res = self.go(manifest_out=self.tmp / "m.json")
        t = self.tiers()
        self.assertEqual(t[1][0], "A"); self.assertEqual(t[11][0], "A")
        self.assertEqual(t[2], ("C", "record_title_disagrees"))
        self.assertEqual(t[3], ("B", "record_has_no_author_names"))
        self.assertEqual(t[4][0], "C")
        self.assertEqual(t[5], ("D", "no_identifier"))
        self.assertEqual(t[6][0], "D"); self.assertEqual(t[7][0], "D")
        self.assertEqual(t[8][0], "A"); self.assertEqual(t[9][0], "A")         # twin pictures are not detectable without looking at pictures
        self.assertEqual(t[10][0], "A")                                          # record agrees; nothing looks at the picture text
        self.assertNotIn("fetch", res); self.assertNotIn("verify", res)

    def test_nothing_is_downloaded_and_no_image_file_is_written(self):
        class Boom:
            requests = 0
            def fetch(self, cid):
                raise AssertionError("record mode must not download")
        cj.run_job(self.cfg, tcj.books(), self.ed, self.au, Boom(), self.meta, log=lambda *_: None)
        self.assertEqual([p for p in self.cfg.work_dir.rglob("*") if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")], [])

    def test_unknown_size_is_b_and_unusable_size_is_not_shown(self):
        self.go(meta={101: (400, 600), 111: (50, 60)})            # 111 too small; 103/others unknown
        t = self.tiers()
        self.assertEqual(t[1][0], "A")
        self.assertEqual(t[11], ("D", "cover_size_unusable_per_metadata"))
        self.cfg.work_dir = self.tmp / "work2"                                    # a fresh job with no metadata at all: never A
        self.go(meta=None); self.assertEqual(self.tiers()[1][0], "B")

    def test_export_contains_only_tier_a_and_says_the_picture_was_not_checked(self):
        out = self.tmp / "out" / "m.json"; self.go(manifest_out=out)
        doc = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(doc["version"], 1); self.assertEqual(sorted(doc["entries"]), ["1", "10", "11", "8", "9"])
        e = doc["entries"]["1"]
        self.assertEqual((e["tier"], e["cover_id"], e["image_checked"]), ("A", 101, False))
        self.assertEqual(e["not_evidenced"], ["image_content"]); self.assertIn("isbn_bound_edition", e["evidence"])
        self.assertIn("NOT checked", doc["definition"])
        self.assertEqual(sorted(covermanifest.load(out)), [1, 8, 9, 10, 11])               # the web app accepts exactly what the job writes
        self.assertFalse(list(out.parent.glob("*.part")))

    def test_export_is_idempotent_and_rerun_keeps_the_same_entries(self):
        out = self.tmp / "m.json"; self.go(manifest_out=out); first = json.loads(out.read_text())["entries"]
        self.go(manifest_out=out); self.assertEqual(json.loads(out.read_text())["entries"], first)

    def test_report_states_record_mode(self):
        res = self.go(manifest_out=self.tmp / "m.json")
        rep = res["report"]; self.assertEqual(rep["mode"], "record")
        txt = cj.format_report(rep)
        self.assertIn("record", txt.lower()); self.assertNotIn("downloaded", txt.split("reasons:")[0].lower())

    def test_bad_mode_is_refused(self):
        self.cfg.mode = "bogus"
        with self.assertRaises(cj.JobError):
            self.go()


class RecordCli(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "manage.py"), "cover-job", *args], capture_output=True, text=True, cwd=str(ROOT), timeout=120)

    def test_default_mode_is_record_and_export_writes_a_manifest(self):
        tmp = Path(tempfile.mkdtemp(prefix="horoof_cli_")); self.addCleanup(shutil.rmtree, tmp, True)
        csvp = tmp / "books.csv"
        import csv
        with open(csvp, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=["book_id", "goodreads_book_id", "title", "authors", "isbn", "isbn13"]); w.writeheader()
            for b in tcj.books():
                w.writerow({"book_id": b["gid"], "goodreads_book_id": b["gid"], "title": b["title"], "authors": b["authors"], "isbn": b["isbn"], "isbn13": b["isbn13"]})
        ed, au = tcj.write_dumps(tmp)
        meta = tmp / "meta.txt.gz"
        with gzip.open(meta, "wt", encoding="utf-8") as fh:
            for cid in (101, 103, 111):
                fh.write(f"{cid}\t400\t600\t2020-01-01\n")
        out = tmp / "manifest.json"
        r = self.run_cli("run", "--work-dir", str(tmp / "w"), "--books-csv", str(csvp), "--editions-dump", str(ed), "--authors-dump", str(au),
                         "--covers-metadata", str(meta), "--manifest-out", str(out))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(out.exists(), r.stdout + r.stderr)
        self.assertIn("1", json.loads(out.read_text())["entries"])
        r2 = self.run_cli("export", "--work-dir", str(tmp / "w"), "--manifest-out", str(tmp / "again.json"))
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr); self.assertTrue((tmp / "again.json").exists())

    def test_network_still_needs_a_contact_in_images_mode(self):
        tmp = Path(tempfile.mkdtemp(prefix="horoof_cli_")); self.addCleanup(shutil.rmtree, tmp, True)
        csvp = tmp / "b.csv"; csvp.write_text("book_id,goodreads_book_id,title,authors,isbn,isbn13\n", encoding="utf-8")
        r = self.run_cli("run", "--work-dir", str(tmp / "w"), "--books-csv", str(csvp), "--network", "--mode", "images")
        self.assertNotEqual(r.returncode, 0); self.assertIn("refused", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
