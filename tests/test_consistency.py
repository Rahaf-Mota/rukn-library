"""Data-source consistency across EVERY page that shows books (home, search, detail + similar books, recommendations,
profile shelves/favourites/history, JSON APIs, export) and the data-mode guard on every one of those routes.

Always-run tests use the TEST-ONLY fixture (kind=dataset). The last class runs the same crawl on a temporary COPY of the real
imported database and is skipped when it is absent; the originals are never modified."""
import html
import json
import re
import shutil
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from horoof import create_app, db
from horoof.services import covers
from horoof.services import users as users_svc
from horoof.services.ingest import ingest_dataset

from .test_realdata import REAL_BUNDLE, REAL_CSV, REAL_DB, make_fixture

PW = "Passw0rd!x"
_T = {}

# every route that can show a book, a shelf, a cover or book ids
PAGES = ("/", "/search?q=fixture", "/search?q=fixture&page=2", "/books/1", "/books/2", "/recommendations", "/recommendations?goals=science&mine=0",
         "/profile?tab=favorites", "/profile?tab=read", "/profile?tab=reading", "/profile?tab=want", "/profile?tab=rated", "/profile?tab=history",
         "/covers/1")
APIS = ("/api/search?q=fixture", "/api/recommendations?mine=1", "/api/recommendations?mine=0&goals=science", "/profile/export.json")


def _no_sockets(self, address, *a, **k):
    """These tests run the site in-process (Flask test client): they never need a socket, so EVERY connect is refused and counted.
    Loopback is not exempt on purpose: a proxy configured on 127.0.0.1 would forward to the Internet."""
    _T["blocked"] = _T.get("blocked", 0) + 1
    raise OSError(f"test blocked a connection to {address!r}")


def setUpModule():
    _T["blocked"] = 0
    _T["patches"] = [mock.patch.object(socket.socket, "connect", _no_sockets),
                     mock.patch.object(covers, "fetch", lambda url, session=None: None)]     # cover downloads never run in these tests
    for p in _T["patches"]:
        p.start()
    tmp = Path(tempfile.mkdtemp(prefix="horoof_consist_"))
    _T["dir"] = tmp
    make_fixture(tmp / "fixture")
    conn = db.connect(tmp / "fixture.db"); db.migrate(conn); ingest_dataset(conn, tmp / "fixture"); conn.close()


def tearDownModule():
    for p in _T["patches"]:
        p.stop()
    shutil.rmtree(_T["dir"], ignore_errors=True)
    if _T["blocked"]:
        raise AssertionError(f"{_T['blocked']} connection attempt(s) were made and blocked")


def build(db_file, mode, artifact_src=None):
    tmp = Path(tempfile.mkdtemp(dir=_T["dir"]))
    shutil.copy(db_file, tmp / "site.db")
    (tmp / "art").mkdir()
    if artifact_src:
        for f in ("model_bundle.joblib", "model_meta.json"):
            shutil.copy(artifact_src / f, tmp / "art" / f)
    app = create_app({"DATABASE": str(tmp / "site.db"), "INSTANCE_DIR": str(tmp), "ARTIFACT_DIR": str(tmp / "art"), "LOG_DIR": str(tmp / "log"),
                      "TESTING": True, "SECRET_KEY": "k", "DATA_MODE": mode})
    return app, tmp


class Visitor:
    def __init__(self, app):
        self.c = app.test_client()

    def token(self):
        return re.search(r'name="csrf-token" content="([^"]+)"', self.c.get("/about").get_data(as_text=True)).group(1)

    def login(self, name):
        return self.c.post("/login", data={"identifier": name, "password": PW, "csrf_token": self.token(), "next": ""})

    def api(self, url, payload):
        return self.c.post(url, json=payload, headers={"X-CSRF-Token": self.token()})


def book_refs(body, as_json=False):
    """(id, title-or-None) for every book a page or API response refers to. Cards give a title; plain links give None."""
    out = set()
    if as_json:
        def walk(o):
            if isinstance(o, dict):
                if isinstance(o.get("id"), int) and "title" in o:
                    out.add((o["id"], o["title"]))
                if isinstance(o.get("book_id"), int):
                    out.add((o["book_id"], None))
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(json.loads(body))
    else:
        out |= {(int(m.group(1)), html.unescape(m.group(2))) for m in re.finditer(r'<h3><a href="/books/(\d+)"[^>]*>(.*?)</a>', body)}
        out |= {(int(m.group(1)), None) for m in re.finditer(r'href="/books/(\d+)"', body)}
    return out


class CrawlMixin:
    """Fill a user's shelves, then check every reference on every page against the active database."""
    def crawl(self, app, tmp, pages=PAGES, apis=APIS, ids=(1, 2, 3, 4, 5)):
        conn = db.connect(tmp / "site.db")
        users_svc.create_user(conn, "crawler", "crawler@example.com", "Crawler", PW)
        known = {r["id"]: (r["title"], r["source"]) for r in conn.execute("SELECT id, title, source FROM books")}
        conn.close()
        v = Visitor(app); self.assertIn(v.login("crawler").status_code, (200, 302))
        for b, st in zip(ids, ("read", "reading", "want", "read", "read")):
            self.assertEqual(v.api("/api/status", {"book_id": b, "status": st}).status_code, 200)
        for b in ids[:3]:
            self.assertEqual(v.api("/api/favorite", {"book_id": b, "on": True}).status_code, 200)
        self.assertEqual(v.api("/api/rate", {"book_id": ids[0], "rating": 5}).status_code, 200)
        seen = {}
        for url in list(pages) + list(apis):
            r = v.c.get(url)
            if url.startswith("/covers/"):
                self.assertIn(r.status_code, (200, 302, 404), url)          # downloads are stubbed out: a placeholder/redirect or 404, never data of another source
                continue
            self.assertEqual(r.status_code, 200, url)
            refs = book_refs(r.get_data(as_text=True), as_json=url in apis)
            seen[url] = len(refs)
            for bid, title in refs:
                self.assertIn(bid, known, f"{url}: book {bid} is not in the active database")
                self.assertEqual(known[bid][1], "dataset", f"{url}: book {bid} is not from the real dataset")
                if title is not None:
                    self.assertEqual(title, known[bid][0], f"{url}: card title differs from the database for book {bid}")
        return seen


class FixtureConsistencyTests(CrawlMixin, unittest.TestCase):
    def test_every_page_and_api_references_only_books_of_the_active_database(self):
        app, tmp = build(_T["dir"] / "fixture.db", "real")
        seen = self.crawl(app, tmp)
        # the crawl really looked at book lists everywhere it should (a page with zero references would pass vacuously)
        for url in ("/", "/search?q=fixture", "/books/1", "/recommendations", "/profile?tab=favorites", "/profile?tab=read", "/profile?tab=reading",
                    "/profile?tab=want", "/profile?tab=rated", "/profile?tab=history", "/api/search?q=fixture", "/api/recommendations?mine=1",
                    "/profile/export.json"):
            self.assertGreater(seen[url], 0, f"{url} showed no books, so nothing was verified there")
        self.assertGreaterEqual(seen["/books/1"], 3)                       # the book itself plus similar books

    def test_similar_books_are_other_books_of_the_same_database(self):
        app, tmp = build(_T["dir"] / "fixture.db", "real")
        conn = db.connect(tmp / "site.db"); known = {r["id"] for r in conn.execute("SELECT id FROM books")}; conn.close()
        for bid in (1, 2, 7):
            body = Visitor(app).c.get(f"/books/{bid}").get_data(as_text=True)
            others = {i for i, _ in book_refs(body)} - {bid}
            self.assertTrue(others and others <= known, bid)

    def test_unknown_book_ids_are_404_everywhere(self):
        app, _ = build(_T["dir"] / "fixture.db", "real")
        v = Visitor(app)
        self.assertEqual(v.c.get("/books/99999").status_code, 404)
        self.assertEqual(v.c.get("/covers/99999").status_code, 404)

    def test_a_mixed_database_is_refused_on_every_book_route(self):
        app, tmp = build(_T["dir"] / "fixture.db", "auto")
        conn = db.connect(tmp / "site.db")
        conn.execute("INSERT INTO books(id, title, source) VALUES (777777, 'Smuggled sample book', 'sample')"); conn.commit(); conn.close()
        c = app.test_client()
        for url in PAGES + APIS:
            r = c.get(url)
            self.assertEqual(r.status_code, 503, url)
            self.assertNotIn("Smuggled", r.get_data(as_text=True), url)
            self.assertNotIn("Fixture Book", r.get_data(as_text=True), url)

    def test_the_wrong_mode_is_refused_on_every_book_route(self):
        app, _ = build(_T["dir"] / "fixture.db", "demo")                   # a real-dataset database served in demo mode
        c = app.test_client()
        for url in PAGES + APIS:
            self.assertEqual(c.get(url).status_code, 503, url)


@unittest.skipUnless(REAL_DB.exists() and REAL_CSV.exists() and (REAL_BUNDLE / "model_bundle.joblib").exists(), "real database / model not present")
class RealCopyConsistencyTests(CrawlMixin, unittest.TestCase):
    def test_every_page_and_api_uses_real_books_on_a_copy_of_the_real_database(self):
        app, tmp = build(REAL_DB, "real", REAL_BUNDLE)
        pages = tuple(u.replace("fixture", "potter") for u in PAGES)
        apis = tuple(u.replace("fixture", "potter") for u in APIS)
        seen = self.crawl(app, tmp, pages, apis, ids=(1, 2, 3, 4, 5))
        self.assertGreaterEqual(seen["/books/1"], 3)
        self.assertGreater(seen["/search?q=potter"], 0)
        self.assertGreater(seen["/profile?tab=history"], 0)
        c = app.test_client()
        self.assertEqual((c.get("/books/10000").status_code, c.get("/books/10001").status_code), (200, 404))
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
