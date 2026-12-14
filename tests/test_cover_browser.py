"""Cover display in a real (headless) Chromium against a local server on a TEMPORARY fixture database.
Nothing leaves the machine: every request that is not to 127.0.0.1 is intercepted by the test (the Open Library cover host is
answered from a picture drawn here, or made to fail; fonts and everything else are refused).  No picture is downloaded or generated
by a model; the 'alternative cover' is a flat test image with a made-up provenance record.  The real database is never opened."""
import io
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image
from werkzeug.serving import make_server

from horoof import db
from . import test_realdata as rd
from .test_realdata import make_app

AR = "غلاف بديل مولّد بالذكاء الاصطناعي — الغلاف الأصلي غير متاح"
EN = "AI-generated alternative cover — original cover unavailable"
try:
    from playwright.sync_api import sync_playwright
    HAVE = True
except Exception:                                              # pragma: no cover
    HAVE = False


def setUpModule():
    rd.setUpModule()


def tearDownModule():
    rd.tearDownModule()


def png(w=200, h=300, color=(30, 90, 60)):
    b = io.BytesIO(); Image.new("RGB", (w, h), color).save(b, "PNG"); return b.getvalue()


@unittest.skipUnless(HAVE, "playwright not installed")
class CoverBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mf = Path(tempfile.mkdtemp(prefix="horoof_br_mf_")); cls.alt = Path(tempfile.mkdtemp(prefix="horoof_br_alt_"))
        cls.manifest = cls.mf / "m.json"
        cls.app, cls.tmp, cls.path = make_app("fixture.db", "real", COVER_MANIFEST=str(cls.manifest), ALT_COVER_DIR=str(cls.alt))
        assert Path(cls.path).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
        conn = db.connect(cls.path)
        rows = conn.execute("SELECT id, goodreads_book_id FROM books WHERE source='dataset' AND goodreads_book_id IS NOT NULL ORDER BY id LIMIT 2").fetchall()
        conn.close()
        cls.orig, cls.plain = rows
        cls.server = make_server("127.0.0.1", 0, cls.app, threaded=True)
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start(); cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close(); cls.pw.stop(); cls.server.shutdown()
        shutil.rmtree(cls.mf, True); shutil.rmtree(cls.alt, True)

    def setUp(self):
        for f in self.alt.iterdir():
            f.unlink()
        self.manifest.write_text(json.dumps({"version": 1, "entries": {str(self.orig["goodreads_book_id"]): {
            "cover_id": 4242, "edition_key": "/books/OL1M", "isbn": "0439023483", "tier": "A", "image_checked": False}}}), encoding="utf-8")

    def put_alt(self):
        name = "general__general__0.webp"
        Image.new("RGB", (200, 300), (10, 20, 30)).save(self.alt / name, "WEBP")
        (self.alt / "provenance.json").write_text(json.dumps({"files": {name: {"model": "test-model", "created": "2026-01-01"}}}), encoding="utf-8")

    def open(self, path, cover_ok, lang="ar"):
        """-> (page, outside) where `outside` lists the hosts the page tried to reach beyond localhost."""
        ctx = self.browser.new_context()
        outside = []
        if lang != "ar":
            ctx.add_cookies([{"name": "horoof_lang", "value": lang, "url": self.base}])

        def handler(route):
            u = urlparse(route.request.url)
            if u.hostname == "127.0.0.1":
                return route.continue_()
            outside.append(u.hostname)
            if u.hostname == "covers.openlibrary.org" and cover_ok:
                return route.fulfill(status=200, content_type="image/png", body=png())
            return route.abort()                                     # failed cover (or anything else): refused, nothing leaves
        ctx.route("**/*", handler)
        page = ctx.new_page(); page.goto(self.base + path, wait_until="load")
        self.addCleanup(ctx.close)
        return page, outside

    def box(self, page):
        return page.locator(".detail-cover .cover")

    def test_original_loads_through_hotlink_and_is_not_labelled_as_generated(self):
        self.put_alt()
        page, outside = self.open(f"/books/{self.orig['id']}", cover_ok=True)
        box = self.box(page); box.locator("img.cover-img.loaded").wait_for(timeout=5000)
        self.assertIn("has-photo", box.get_attribute("class")); self.assertNotIn("cover-generated", box.get_attribute("class"))
        self.assertEqual(box.locator(".cover-ai").count(), 0)
        self.assertIn("covers.openlibrary.org/b/id/4242-L.jpg", box.locator("img.cover-img").get_attribute("src"))
        self.assertTrue(set(outside) <= {"covers.openlibrary.org", "fonts.googleapis.com", "fonts.gstatic.com"}, outside)   # no other host

    def test_failed_original_is_replaced_by_the_labelled_alternative_in_arabic(self):
        self.put_alt()
        page, _ = self.open(f"/books/{self.orig['id']}", cover_ok=False)
        box = self.box(page); box.locator(".cover-ai").wait_for(timeout=5000)
        self.assertEqual(box.locator(".cover-ai").inner_text().strip(), AR)
        self.assertIn(AR, box.get_attribute("aria-label")); self.assertIn("cover-generated", box.get_attribute("class"))
        box.locator("img.cover-alt-img.loaded").wait_for(timeout=5000)
        self.assertIn("/alt-covers/general__general__0.webp", box.locator("img.cover-alt-img").get_attribute("src"))
        self.assertEqual(box.locator("img[src*='openlibrary']").count(), 0)               # the failed original is gone
        self.assertEqual(box.locator(".cover-title").count(), 1)                          # title/author remain live text
        self.assertNotIn("cover-missing", box.get_attribute("class"))

    def test_failed_original_in_english(self):
        self.put_alt()
        page, _ = self.open(f"/books/{self.orig['id']}", cover_ok=False, lang="en")
        box = self.box(page); box.locator(".cover-ai").wait_for(timeout=5000)
        self.assertEqual(box.locator(".cover-ai").inner_text().strip(), EN)
        self.assertIn(EN, box.get_attribute("aria-label")); self.assertNotIn("الغلاف", box.get_attribute("aria-label"))

    def test_failed_original_without_any_alternative_keeps_the_honest_placeholder(self):
        page, _ = self.open(f"/books/{self.orig['id']}", cover_ok=False)
        box = self.box(page); box.locator(".cover-na").wait_for(state="visible", timeout=5000)
        self.assertIn("cover-missing", box.get_attribute("class")); self.assertEqual(box.locator(".cover-ai").count(), 0)
        self.assertEqual(box.locator(".cover-na").inner_text().strip(), "الغلاف غير متاح")
        self.assertEqual(box.locator("img").count(), 0)

    def test_book_without_original_shows_the_labelled_alternative_directly_in_both_languages(self):
        self.put_alt()
        for lang, label in (("ar", AR), ("en", EN)):
            page, _ = self.open(f"/books/{self.plain['id']}", cover_ok=False, lang=lang)
            box = self.box(page); box.locator("img.cover-alt-img.loaded").wait_for(timeout=5000)
            self.assertEqual(box.locator(".cover-ai").inner_text().strip(), label, lang)
            self.assertEqual(box.locator("img[src*='openlibrary']").count(), 0, lang)    # this book's own box never had an original
            # (other cards on the page, e.g. similar books, may legitimately request theirs)

    def test_failed_alternative_degrades_to_the_placeholder_and_drops_the_label(self):
        self.put_alt()
        page, _ = self.open(f"/books/{self.plain['id']}", cover_ok=False)
        (self.alt / "general__general__0.webp").write_bytes(b"not an image")              # the file is served but is not a picture
        page.reload(wait_until="load")
        box = self.box(page); box.locator(".cover-na").wait_for(state="visible", timeout=5000)
        self.assertIn("cover-missing", box.get_attribute("class")); self.assertEqual(box.locator(".cover-ai").count(), 0)
        self.assertNotIn(AR, box.get_attribute("aria-label"))


if __name__ == "__main__":
    unittest.main()
