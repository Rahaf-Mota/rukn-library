"""cover-job: one resumable job that finds, downloads and verifies an original cover for every book.

Phases (each is idempotent; `run` executes them in order and a re-run continues where the last one stopped):

  plan     books -> identifiers (ISBN-10, ISBN-13, ISBN-13 derived from a valid ISBN-10; conflicts are flagged)
  index    stream the Open Library editions/authors DUMPS once, keep only the editions that carry one of OUR ISBNs
           (cover ids, title, authors).  No per-book API call is needed to learn which cover id belongs to which ISBN.
  fetch    download the images by cover id through a provider (rate limited, retried, resumable, never repeated)
  verify   technical checks, shared-image check, record-vs-book title/author agreement, OCR of the picture
  decide   tiers  A (shown) / B / C / D  -> see decide_book()
  report   counts with explicit denominators + review queue + a seeded audit sample

Everything lives in a work directory (a SQLite ledger + images/ + review/). The application database is never written:
books come from a CSV or from a database opened READ-ONLY.  A cover is never chosen by title similarity alone: the
only link between a book and a cover is an identifier (ISBN) found in the source record.
"""
from __future__ import annotations

import csv
import difflib
import gzip
import hashlib
import json
import os
import random
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlparse

from ..ml import data as dataio
from . import covermanifest
from . import covers as covers_svc

SCHEMA = 1
PHASES = ("plan", "index", "metadata", "fetch", "verify", "decide", "report", "export")
STOP = {"the", "a", "an", "of", "and", "in", "on", "to", "for", "by", "s"}
MAX_CANDIDATES_PER_BOOK = 3
ALLOWED_IMAGE_HOSTS = ("covers.openlibrary.org", "archive.org")        # each redirect hop is checked too


class JobError(Exception):
    pass


@dataclass
class JobConfig:
    work_dir: Path
    max_attempts: int = 5
    backoff_base: float = 60.0              # seconds; doubles per attempt
    backoff_cap: float = 6 * 3600.0
    request_interval: float = 1.0           # minimum seconds between requests to the cover host
    max_image_bytes: int = 3_000_000
    ocr: bool = True
    # "record": covers are shown straight from Open Library by cover id (nothing is downloaded or checked by eye/OCR);
    # tier A rests on record-level evidence only.  "images": the picture is downloaded and checked too (needs a provider).
    mode: str = "images"
    ocr_lang: str = "eng"
    ocr_title_min: float = 0.5              # share of the book's title words found on the picture
    audit_sample: int = 370                 # about +-5% at 95% confidence for a large population
    seed: int = 20260101
    checkpoint_lines: int = 500_000
    clock: object = time.time
    sleep: object = time.sleep


# ---- identifiers -------------------------------------------------------------------------------------------------
def isbn10_to_13(isbn10: str) -> str:
    """Deterministic conversion of a VALID ISBN-10 (978 + first nine digits + new check digit). Not a guess."""
    if not isbn10 or not re.fullmatch(r"\d{9}[\dX]", isbn10):
        return ""
    core = "978" + isbn10[:9]
    total = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core))
    return core + str((10 - total % 10) % 10)


def book_identifiers(isbn10_raw, isbn13_raw) -> dict:
    i10, i13 = dataio.clean_isbn10(isbn10_raw), dataio.clean_isbn13(isbn13_raw)
    derived = isbn10_to_13(i10)
    conflict = bool(i13 and derived and i13 != derived)
    return {"isbn10": i10, "isbn13": i13, "isbn13_derived": derived if derived and derived != i13 else "", "conflict": conflict}


# ---- text normalisation ------------------------------------------------------------------------------------------
def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def title_tokens(title: str) -> list[str]:
    s = re.sub(r"\(.*?\)", " ", title or "")                       # "(The Hunger Games, #1)" series note
    s = re.split(r"[:]| - ", s, maxsplit=1)[0]                      # main title before the subtitle
    return [w for w in re.findall(r"[a-z0-9]+", _ascii(s)) if w not in STOP]


def author_surnames(authors: str) -> set[str]:
    out = set()
    for part in re.split(r"[,;&]| and ", authors or ""):
        part = re.sub(r"\(.*?\)", " ", part)
        words = re.findall(r"[a-z]+", _ascii(part))
        if words and len(words[-1]) >= 2:
            out.add(words[-1])
    return out


def titles_agree(book_title: str, record_title: str) -> bool:
    a, b = set(title_tokens(book_title)), set(title_tokens(record_title))
    if not a or not b:
        return False
    if len(a & b) / len(a | b) >= 0.7:                      # deliberately strict: a wrong agreement shows a wrong cover
        return True
    small, big = (a, b) if len(a) <= len(b) else (b, a)
    return len(small) >= 2 and small <= big


def authors_agree(book_authors: str, record_names: list[str]) -> bool | None:
    """True/False, or None when the record has no usable author names (unknown, never treated as agreement)."""
    theirs = set()
    for n in record_names:
        theirs |= author_surnames(n)
    if not theirs:
        return None
    return bool(author_surnames(book_authors) & theirs)


# ---- ledger ------------------------------------------------------------------------------------------------------
LEDGER_SQL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS book (
  gid INTEGER PRIMARY KEY, csv_book_id INTEGER, title TEXT, authors TEXT,
  isbn10 TEXT, isbn13 TEXT, isbn13_derived TEXT, conflict INTEGER DEFAULT 0,
  tier TEXT, reason TEXT, best_candidate INTEGER, decided_at REAL);
CREATE TABLE IF NOT EXISTS edition (
  isbn TEXT, edition_key TEXT, title TEXT, author_keys TEXT, author_names TEXT, cover_ids TEXT,
  PRIMARY KEY (isbn, edition_key));
CREATE TABLE IF NOT EXISTS candidate (
  id INTEGER PRIMARY KEY AUTOINCREMENT, gid INTEGER, cover_id INTEGER, isbn TEXT, edition_key TEXT, rank INTEGER,
  state TEXT DEFAULT 'pending',            -- pending | downloaded | gone | invalid | exhausted
  attempts INTEGER DEFAULT 0, next_try_at REAL DEFAULT 0, last_error TEXT DEFAULT '', http_status INTEGER,
  sha256 TEXT, file TEXT, width INTEGER, height INTEGER, bytes INTEGER, dhash TEXT,
  record_title TEXT, record_authors TEXT, title_agree INTEGER, author_agree INTEGER,
  meta_w INTEGER, meta_h INTEGER, meta_ok INTEGER,
  technical_ok INTEGER, shared_with INTEGER DEFAULT 0, ocr_done INTEGER DEFAULT 0, ocr_title_score REAL, ocr_author_hit INTEGER,
  ocr_pass INTEGER, verified_at REAL,
  UNIQUE (gid, cover_id));
CREATE TABLE IF NOT EXISTS step (name TEXT PRIMARY KEY, state TEXT, cursor INTEGER DEFAULT 0, detail TEXT DEFAULT '', updated_at REAL);
CREATE TABLE IF NOT EXISTS run (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at REAL, finished_at REAL, phases TEXT, requests INTEGER DEFAULT 0, outcome TEXT);
CREATE INDEX IF NOT EXISTS candidate_state ON candidate(state, next_try_at);
CREATE INDEX IF NOT EXISTS candidate_sha ON candidate(sha256);
"""


class Ledger:
    def __init__(self, work_dir: Path):
        self.dir = Path(work_dir)
        (self.dir / "images").mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "ledger.sqlite"
        self.conn = sqlite3.connect(self.path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(LEDGER_SQL)
        if self.get("schema") is None:
            self.put("schema", str(SCHEMA))
        elif self.get("schema") != str(SCHEMA):
            raise JobError(f"ledger schema {self.get('schema')} is not supported (expected {SCHEMA})")

    def get(self, key):
        r = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def put(self, key, value):
        self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
        self.conn.commit()

    def step(self, name, state=None, cursor=None, detail=None, now=0.0):
        row = self.conn.execute("SELECT * FROM step WHERE name=?", (name,)).fetchone()
        if state is None:
            return row
        self.conn.execute(
            "INSERT INTO step(name,state,cursor,detail,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
            "state=excluded.state, cursor=COALESCE(?,cursor), detail=COALESCE(?,detail), updated_at=excluded.updated_at",
            (name, state, cursor or 0, detail or "", now, cursor, detail))
        self.conn.commit()

    def close(self):
        self.conn.close()


class Lock:
    """One job at a time per work directory (a stale lock of a dead process is taken over)."""
    def __init__(self, work_dir: Path):
        self.path = Path(work_dir) / ".lock"

    def __enter__(self):
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY); os.write(fd, str(os.getpid()).encode()); os.close(fd)
                return self
            except FileExistsError:
                try:
                    pid = int(self.path.read_text() or 0)
                    os.kill(pid, 0)
                except (ValueError, ProcessLookupError):
                    self.path.unlink(missing_ok=True); continue
                except PermissionError:
                    pass
                raise JobError(f"another cover-job is running on this work directory (lock: {self.path})")
        raise JobError("could not take the lock")

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


# ---- guards -----------------------------------------------------------------------------------------------------
def check_paths(work_dir: Path, books_db: Path | None, project_root: Path):
    wd = Path(work_dir).resolve()
    inst = (project_root / "instance").resolve()
    if wd == inst or inst in wd.parents:
        raise JobError("refused: the work directory must not be inside instance/")
    if books_db is not None:
        bp = Path(books_db).resolve()
        if bp == inst or inst in bp.parents or bp.name == "horoof.db":
            raise JobError("refused: this phase does not read the application database; use --books-csv "
                           "(or a copy of the database kept elsewhere)")


# ---- phase 1: plan ----------------------------------------------------------------------------------------------
def load_books_csv(path) -> list[dict]:
    out = []
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            out.append({"gid": int(float(r["goodreads_book_id"])), "csv_book_id": int(float(r.get("book_id") or 0)),
                        "title": r.get("title") or "", "authors": r.get("authors") or "",
                        "isbn": r.get("isbn"), "isbn13": r.get("isbn13")})
    return out


def load_books_db_readonly(path) -> list[dict]:
    conn = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True); conn.row_factory = sqlite3.Row
    try:
        return [{"gid": r["goodreads_book_id"], "csv_book_id": r["id"], "title": r["title"], "authors": r["authors"],
                 "isbn": r["isbn"], "isbn13": r["isbn13"]}
                for r in conn.execute("SELECT id, goodreads_book_id, title, authors, isbn, isbn13 FROM books "
                                      "WHERE source='dataset' AND goodreads_book_id IS NOT NULL")]
    finally:
        conn.close()


def phase_plan(led: Ledger, cfg: JobConfig, books: list[dict]) -> dict:
    n = 0
    for b in books:
        ids = book_identifiers(b["isbn"], b["isbn13"])
        led.conn.execute(
            "INSERT INTO book(gid,csv_book_id,title,authors,isbn10,isbn13,isbn13_derived,conflict) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(gid) DO UPDATE SET csv_book_id=excluded.csv_book_id, title=excluded.title, authors=excluded.authors, "
            "isbn10=excluded.isbn10, isbn13=excluded.isbn13, isbn13_derived=excluded.isbn13_derived, conflict=excluded.conflict",
            (b["gid"], b["csv_book_id"], b["title"], b["authors"], ids["isbn10"], ids["isbn13"], ids["isbn13_derived"], int(ids["conflict"])))
        n += 1
    led.conn.commit()
    led.step("plan", "done", detail=f"{n} books", now=cfg.clock())
    return {"books": n}


def wanted_isbns(led: Ledger) -> dict[str, set[int]]:
    want: dict[str, set[int]] = {}
    for r in led.conn.execute("SELECT gid, isbn10, isbn13, isbn13_derived FROM book"):
        for isbn in (r["isbn10"], r["isbn13"], r["isbn13_derived"]):
            if isbn:
                want.setdefault(isbn, set()).add(r["gid"])
    return want


# ---- phase 2: index (streams the dumps) ------------------------------------------------------------------------------
ISBN_FIELD = re.compile(r'"isbn_1[03]"\s*:\s*\[([^\]]*)\]')
ISBN_VAL = re.compile(r'"([0-9Xx\- ]{9,17})"')


def _open_dump(path):
    p = str(path)
    return gzip.open(p, "rt", encoding="utf-8", errors="replace", newline="") if p.endswith(".gz") else open(p, encoding="utf-8", errors="replace", newline="")


def _norm_isbn(s: str) -> str:
    return re.sub(r"[^0-9X]", "", s.upper())


def phase_index(led: Ledger, cfg: JobConfig, editions_dump, authors_dump=None, progress=None, stop_after_lines=None) -> dict:
    """Pass 1 (editions): keep the editions carrying one of our ISBNs.  Pass 2 (authors): names for the author keys kept.
    A gzip file cannot be seeked, so a resumed run re-reads (without parsing) the lines already processed."""
    want = wanted_isbns(led)
    st = led.step("index_editions")
    if st and st["state"] == "done":
        pass
    else:
        start = st["cursor"] if st else 0
        seen = parsed = with_isbn = 0
        with _open_dump(editions_dump) as fh:
            for lineno, line in enumerate(fh, 1):
                if lineno <= start:
                    continue
                if stop_after_lines is not None and lineno > stop_after_lines:
                    led.conn.commit(); led.step("index_editions", "partial", cursor=lineno - 1, now=cfg.clock())
                    return {"stopped_at": lineno - 1}
                parts = line.rstrip("\n").split("\t", 4)
                if len(parts) < 5 or parts[0] != "/type/edition":
                    continue
                parsed += 1
                js = parts[4]
                hits = set()
                for m in ISBN_FIELD.finditer(js):
                    hits |= {_norm_isbn(v) for v in ISBN_VAL.findall(m.group(1))}
                if hits:
                    with_isbn += 1
                hit = hits & want.keys()
                if hit:
                    try:
                        rec = json.loads(js)
                    except ValueError:
                        continue
                    covers = [c for c in rec.get("covers") or [] if isinstance(c, int) and c > 0]
                    akeys = [a.get("key") for a in rec.get("authors") or [] if isinstance(a, dict) and a.get("key")]
                    title = rec.get("title") or ""
                    for isbn in hit:
                        led.conn.execute("INSERT OR REPLACE INTO edition(isbn,edition_key,title,author_keys,author_names,cover_ids) VALUES(?,?,?,?,?,?)",
                                         (isbn, parts[1], title, json.dumps(akeys), "[]", json.dumps(covers)))
                if lineno % cfg.checkpoint_lines == 0:
                    led.conn.commit(); led.step("index_editions", "partial", cursor=lineno, now=cfg.clock())
                    if progress:
                        progress("editions", lineno)
                if not led.get("format_ok") and parsed >= 2000:
                    if with_isbn == 0:
                        raise JobError("the editions dump does not look as expected: none of the first 2000 edition records has an "
                                       "isbn_10/isbn_13 field. Check the file/format before continuing.")
                    led.put("format_ok", "1")
        led.conn.commit()
        led.step("index_editions", "done", cursor=0, detail=f"{parsed} edition records read", now=cfg.clock())
    if authors_dump:
        _index_authors(led, cfg, authors_dump)
    n = led.conn.execute("SELECT COUNT(DISTINCT isbn) n FROM edition").fetchone()["n"]
    return {"isbns_found": n, "of_wanted": len(want)}


def _index_authors(led: Ledger, cfg: JobConfig, authors_dump):
    st = led.step("index_authors")
    if st and st["state"] == "done":
        return
    needed = set()
    for r in led.conn.execute("SELECT author_keys FROM edition"):
        needed |= set(json.loads(r["author_keys"]))
    names = {}
    if needed:
        with _open_dump(authors_dump) as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t", 4)
                if len(parts) < 5 or parts[0] != "/type/author" or parts[1] not in needed:
                    continue
                try:
                    rec = json.loads(parts[4])
                except ValueError:
                    continue
                nm = rec.get("name") or rec.get("personal_name") or ""
                if nm:
                    names[parts[1]] = nm
    for r in led.conn.execute("SELECT isbn, edition_key, author_keys FROM edition").fetchall():
        got = [names[k] for k in json.loads(r["author_keys"]) if k in names]
        led.conn.execute("UPDATE edition SET author_names=? WHERE isbn=? AND edition_key=?", (json.dumps(got, ensure_ascii=False), r["isbn"], r["edition_key"]))
    led.conn.commit()
    led.step("index_authors", "done", detail=f"{len(names)} of {len(needed)} author keys named", now=cfg.clock())


def build_candidates(led: Ledger) -> int:
    """book x edition (matched through one of the book's own ISBNs) x cover id.  The ISBN is the only link."""
    created = 0
    for b in led.conn.execute("SELECT gid, isbn10, isbn13, isbn13_derived FROM book").fetchall():
        isbns = [i for i in (b["isbn10"], b["isbn13"], b["isbn13_derived"]) if i]
        if not isbns:
            continue
        marks = ",".join("?" * len(isbns))
        eds = led.conn.execute(f"SELECT isbn, edition_key, title, author_names, cover_ids FROM edition WHERE isbn IN ({marks}) "
                               f"ORDER BY edition_key", isbns).fetchall()
        rank, seen = 0, set()
        for e in eds:
            for cid in json.loads(e["cover_ids"]):
                if cid in seen or rank >= MAX_CANDIDATES_PER_BOOK:
                    continue
                seen.add(cid); rank += 1
                cur = led.conn.execute(
                    "INSERT OR IGNORE INTO candidate(gid,cover_id,isbn,edition_key,rank,record_title,record_authors) VALUES(?,?,?,?,?,?,?)",
                    (b["gid"], cid, e["isbn"], e["edition_key"], rank, e["title"], e["author_names"]))
                created += cur.rowcount
    led.conn.commit()
    return created


# ---- covers metadata (sizes known from the dump, no image needed) -------------------------------------------------------
def phase_metadata(led: Ledger, cfg: JobConfig, metadata: dict) -> dict:
    out = {"usable": 0, "unusable": 0, "unknown": 0}
    for r in led.conn.execute("SELECT id, cover_id FROM candidate").fetchall():
        dims = metadata.get(r["cover_id"])
        if dims is None:
            led.conn.execute("UPDATE candidate SET meta_w=NULL, meta_h=NULL, meta_ok=NULL WHERE id=?", (r["id"],)); out["unknown"] += 1; continue
        w, h = dims
        ok = int(w >= covers_svc.MIN_W and h >= covers_svc.MIN_H and covers_svc.RATIO[0] <= w / h <= covers_svc.RATIO[1])
        led.conn.execute("UPDATE candidate SET meta_w=?, meta_h=?, meta_ok=? WHERE id=?", (w, h, ok, r["id"]))
        out["usable" if ok else "unusable"] += 1
    led.conn.commit()
    return out


EVIDENCE_A = ["isbn_bound_edition", "record_title_agrees", "record_author_agrees", "cover_id_used_by_one_book", "metadata_dimensions_ok"]


def decide_record(book, cand, owners: int) -> tuple[str, str]:
    """Tier for one candidate from RECORD-level evidence only (no picture is looked at).
    A  the edition was found through one of the book's own ISBNs (no ISBN-10/13 conflict), its title and author agree with
       the book, its cover id is used by no other book, and the covers metadata says the size is usable.
    B  nothing contradicts it but a piece of evidence is missing (no author in the record, or no size information).
    C  evidence against it: ISBN conflict, title/author disagree, the cover id is shared by several books."""
    if book["conflict"]:
        return "C", "isbn10_isbn13_conflict"
    if owners > 1:
        return "C", "cover_id_used_by_several_books"
    if not titles_agree(book["title"], cand["record_title"]):
        return "C", "record_title_disagrees"
    agree = authors_agree(book["authors"], json.loads(cand["record_authors"] or "[]"))
    if agree is False:
        return "C", "record_author_disagrees"
    if agree is None:
        return "B", "record_has_no_author_names"
    if cand["meta_ok"] is None:
        return "B", "dimensions_not_checked"
    return "A", "isbn_bound_record_agrees"


def phase_decide_record(led: Ledger, cfg: JobConfig) -> dict:
    counts = {"A": 0, "B": 0, "C": 0, "D": 0}
    owners = {r["cover_id"]: r["n"] for r in led.conn.execute("SELECT cover_id, COUNT(DISTINCT gid) n FROM candidate GROUP BY cover_id")}
    for b in led.conn.execute("SELECT * FROM book").fetchall():
        cands = led.conn.execute("SELECT * FROM candidate WHERE gid=? ORDER BY rank", (b["gid"],)).fetchall()
        has_id = bool(b["isbn10"] or b["isbn13"] or b["isbn13_derived"])
        best, tier, reason = None, "D", ""
        usable = [c for c in cands if c["meta_ok"] != 0]
        for c in usable:
            t, why = decide_record(b, c, owners.get(c["cover_id"], 1))
            led.conn.execute("UPDATE candidate SET title_agree=?, author_agree=? WHERE id=?",
                             (int(titles_agree(b["title"], c["record_title"])),
                              None if (a := authors_agree(b["authors"], json.loads(c["record_authors"] or "[]"))) is None else int(a), c["id"]))
            if best is None or t < tier:
                best, tier, reason = c["id"], t, why
        if best is None:
            reason = ("no_identifier" if not has_id else
                      "no_open_library_edition_with_a_cover_for_these_isbns" if not cands else "cover_size_unusable_per_metadata")
        led.conn.execute("UPDATE book SET tier=?, reason=?, best_candidate=?, decided_at=? WHERE gid=?", (tier, reason, best, cfg.clock(), b["gid"]))
        counts[tier] += 1
    led.conn.commit()
    return counts


def phase_export(led: Ledger, cfg: JobConfig, out_path) -> dict:
    """Write the cover manifest (tier A only) atomically.  The web app only ever READS it."""
    entries = {}
    for r in led.conn.execute("SELECT b.gid, c.cover_id, c.edition_key, c.isbn FROM book b JOIN candidate c ON c.id=b.best_candidate "
                              "WHERE b.tier='A' ORDER BY b.gid"):
        entries[str(r["gid"])] = {"cover_id": r["cover_id"], "edition_key": r["edition_key"], "isbn": r["isbn"], "tier": "A",
                                  "evidence": EVIDENCE_A, "not_evidenced": ["image_content"], "image_checked": False}
    doc = {"version": 1, "generated_at": int(cfg.clock()), "mode": cfg.mode,
           "definition": "tier A = ISBN-bound Open Library edition whose title and author agree with the book, cover id used by one "
                         "book, size usable per covers metadata. The picture itself was NOT checked (no OCR, no visual review).",
           "entries": entries}
    out = Path(out_path); out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".part"); tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8"); tmp.replace(out)
    return {"entries": len(entries), "path": str(out)}


# ---- phase 3: fetch ---------------------------------------------------------------------------------------------
@dataclass
class FetchResult:
    status: str                     # ok | gone (definitely no image) | transient (try later) | invalid (not an acceptable image)
    data: bytes = b""
    http_status: int | None = None
    error: str = ""
    retry_after: float = 0.0


class HttpCoverProvider:
    """Cover images BY COVER ID from covers.openlibrary.org.  The Open Library documentation says the Covers API is meant for
    displaying covers and not for bulk download, so this provider is OFF unless the operator enables it explicitly
    (--network) and gives a contact address; it is polite (one request at a time, minimum interval, Retry-After honoured)."""
    def __init__(self, cfg: JobConfig, contact: str, session=None):
        if not contact or "@" not in contact and "://" not in contact:
            raise JobError("a contact (e-mail or URL) is required for the User-Agent")
        import requests
        self.cfg, self.session = cfg, session or requests.Session()
        self.ua = f"Horoof-cover-job/1.0 ({contact})"
        self.last = 0.0
        self.requests = 0

    @staticmethod
    def host_ok(url: str) -> bool:
        p = urlparse(url); h = (p.hostname or "").lower()
        return p.scheme == "https" and any(h == s or h.endswith("." + s) for s in ALLOWED_IMAGE_HOSTS)

    def fetch(self, cover_id: int) -> FetchResult:
        url = f"https://covers.openlibrary.org/b/id/{int(cover_id)}-L.jpg?default=false"
        wait = self.cfg.request_interval - (self.cfg.clock() - self.last)
        if wait > 0:
            self.cfg.sleep(wait)
        try:
            for _ in range(4):
                if not self.host_ok(url):
                    return FetchResult("transient", error=f"redirect to a host that is not allowed: {urlparse(url).hostname}")
                self.last = self.cfg.clock(); self.requests += 1
                r = self.session.get(url, timeout=(5, 20), stream=True, allow_redirects=False, headers={"User-Agent": self.ua})
                if r.status_code in (301, 302, 303, 307, 308):
                    url = urljoin(url, r.headers.get("Location", "")); continue
                if r.status_code in (404, 410):
                    return FetchResult("gone", http_status=r.status_code)
                if r.status_code in (403, 429) or r.status_code >= 500:
                    ra = r.headers.get("Retry-After", "")
                    return FetchResult("transient", http_status=r.status_code, error=f"HTTP {r.status_code}",
                                       retry_after=float(ra) if ra.isdigit() else 0.0)
                if r.status_code != 200:
                    return FetchResult("transient", http_status=r.status_code, error=f"HTTP {r.status_code}")
                if not r.headers.get("Content-Type", "").lower().startswith("image/"):
                    return FetchResult("invalid", http_status=200, error="not an image")
                data = b""
                for chunk in r.iter_content(65536):
                    data += chunk
                    if len(data) > self.cfg.max_image_bytes:
                        return FetchResult("invalid", http_status=200, error="too large")
                return FetchResult("ok", data, 200)
            return FetchResult("transient", error="too many redirects")
        except Exception as exc:                              # requests.RequestException and friends
            return FetchResult("transient", error=type(exc).__name__)


def _dhash(data: bytes) -> str:
    from PIL import Image
    import io
    im = Image.open(io.BytesIO(data)).convert("L").resize((9, 8))
    px = list(im.getdata())
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    return f"{bits:016x}"


def load_covers_metadata(path) -> dict[int, tuple[int, int]]:
    """ol_dump_covers_metadata (id, width, height, created): lets us skip ids whose size is already known to be unusable."""
    out = {}
    with _open_dump(path) as fh:
        for line in fh:
            p = line.rstrip("\n").split("\t")
            if len(p) >= 3 and p[0].isdigit():
                try:
                    out[int(p[0])] = (int(p[1]), int(p[2]))
                except ValueError:
                    pass
    return out


def phase_fetch(led: Ledger, cfg: JobConfig, provider, metadata=None, max_seconds=None, progress=None) -> dict:
    out = {"downloaded": 0, "reused": 0, "gone": 0, "invalid": 0, "transient": 0, "exhausted": 0, "skipped_by_metadata": 0,
           "not_due": 0, "pending_left": 0, "stopped_by_budget": False}
    t0 = cfg.clock()
    now = cfg.clock()
    rows = led.conn.execute("SELECT id, gid, cover_id, attempts FROM candidate WHERE state='pending' AND next_try_at<=? ORDER BY rank, id", (now,)).fetchall()
    for n, r in enumerate(rows, 1):
        if max_seconds is not None and cfg.clock() - t0 >= max_seconds:
            out["stopped_by_budget"] = True; break
        cid = r["cover_id"]
        # an image already downloaded for this cover id (another book/edition) is never downloaded again
        same = led.conn.execute("SELECT sha256, file, width, height, bytes, dhash FROM candidate WHERE cover_id=? AND state='downloaded' LIMIT 1", (cid,)).fetchone()
        if same:
            led.conn.execute("UPDATE candidate SET state='downloaded', sha256=?, file=?, width=?, height=?, bytes=?, dhash=? WHERE id=?",
                             (same["sha256"], same["file"], same["width"], same["height"], same["bytes"], same["dhash"], r["id"]))
            led.conn.commit(); out["reused"] += 1; continue
        if metadata and cid in metadata:
            w, h = metadata[cid]
            if w < covers_svc.MIN_W or h < covers_svc.MIN_H or not (covers_svc.RATIO[0] <= w / h <= covers_svc.RATIO[1]):
                led.conn.execute("UPDATE candidate SET state='invalid', last_error='size known from metadata: unusable', width=?, height=? WHERE id=?", (w, h, r["id"]))
                led.conn.commit(); out["skipped_by_metadata"] += 1; continue
        if provider is None:
            out["pending_left"] += 1; continue
        res = provider.fetch(cid)
        attempts = r["attempts"] + 1
        if res.status == "ok":
            info = covers_svc.validate_image(res.data)
            if info is None:
                led.conn.execute("UPDATE candidate SET state='invalid', attempts=?, last_error='not an acceptable cover image', http_status=? WHERE id=?",
                                 (attempts, res.http_status, r["id"]))
                out["invalid"] += 1
            else:
                sha = hashlib.sha256(res.data).hexdigest()
                rel = f"images/{sha[:2]}/{sha}.{info[0]}"
                path = led.dir / rel
                if not path.is_file():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(path.suffix + ".part"); tmp.write_bytes(res.data); tmp.replace(path)
                led.conn.execute("UPDATE candidate SET state='downloaded', attempts=?, http_status=200, sha256=?, file=?, width=?, height=?, bytes=?, dhash=?, last_error='' WHERE id=?",
                                 (attempts, sha, rel, info[2], info[3], len(res.data), _dhash(res.data), r["id"]))
                out["downloaded"] += 1
        elif res.status == "gone":
            led.conn.execute("UPDATE candidate SET state='gone', attempts=?, http_status=?, last_error='' WHERE id=?", (attempts, res.http_status, r["id"]))
            out["gone"] += 1
        elif res.status == "invalid":
            led.conn.execute("UPDATE candidate SET state='invalid', attempts=?, http_status=?, last_error=? WHERE id=?", (attempts, res.http_status, res.error, r["id"]))
            out["invalid"] += 1
        else:                                                             # transient: retried later with backoff, never "missing"
            if attempts >= cfg.max_attempts:
                led.conn.execute("UPDATE candidate SET state='exhausted', attempts=?, http_status=?, last_error=? WHERE id=?", (attempts, res.http_status, res.error, r["id"]))
                out["exhausted"] += 1
            else:
                delay = max(res.retry_after, min(cfg.backoff_cap, cfg.backoff_base * 2 ** (attempts - 1)))
                led.conn.execute("UPDATE candidate SET attempts=?, next_try_at=?, http_status=?, last_error=? WHERE id=?",
                                 (attempts, cfg.clock() + delay, res.http_status, res.error, r["id"]))
                out["transient"] += 1
        led.conn.commit()
        if progress and n % 200 == 0:
            progress("fetch", n, out)
    out["not_due"] = led.conn.execute("SELECT COUNT(*) n FROM candidate WHERE state='pending' AND next_try_at>?", (cfg.clock(),)).fetchone()["n"]
    out["pending_left"] += out["not_due"]
    return out


# ---- phase 4: verify --------------------------------------------------------------------------------------------
def _fuzzy_in(token: str, words: set[str]) -> bool:
    if token in words:
        return True
    if len(token) >= 5:
        return any(abs(len(w) - len(token)) <= 1 and difflib.SequenceMatcher(None, token, w).ratio() >= 0.85 for w in words)
    return False


def ocr_words(path: Path, lang="eng") -> set[str]:
    import pytesseract
    from PIL import Image, ImageOps
    im = Image.open(path).convert("L")
    if im.width < 600:
        scale = 600 / im.width
        im = im.resize((600, int(im.height * scale)))
    words: set[str] = set()
    for variant in (im, ImageOps.invert(im)):                      # dark-on-light and light-on-dark lettering
        txt = pytesseract.image_to_string(variant, lang=lang, config="--psm 11", timeout=30)
        words |= set(re.findall(r"[a-z0-9]+", _ascii(txt)))
    return words


def ocr_judge(book_title: str, book_authors: str, words: set[str], title_min: float) -> tuple[float, bool, bool]:
    toks = sorted(set(w for w in title_tokens(book_title) if len(w) >= 3), key=len, reverse=True)[:6]
    score = (sum(1 for t in toks if _fuzzy_in(t, words)) / len(toks)) if toks else 0.0
    author = any(len(s) >= 3 and _fuzzy_in(s, words) for s in author_surnames(book_authors))
    ok = bool(toks) and score >= title_min and (author or (score == 1.0 and len(toks) >= 2))
    return round(score, 3), author, ok


def phase_verify(led: Ledger, cfg: JobConfig, ocr_func=None) -> dict:
    out = {"verified": 0, "ocr_run": 0, "ocr_unavailable": 0}
    ocr_func = ocr_func or (ocr_words if cfg.ocr else None)
    if ocr_func is ocr_words:
        try:
            import pytesseract
            pytesseract.get_tesseract_version()
        except Exception:
            ocr_func = None
    for r in led.conn.execute("SELECT c.*, b.title AS btitle, b.authors AS bauthors FROM candidate c JOIN book b ON b.gid=c.gid "
                              "WHERE c.state='downloaded' AND c.verified_at IS NULL").fetchall():
        path = led.dir / r["file"]
        ok = int(path.is_file() and covers_svc.validate_image(path.read_bytes()) is not None)
        names = json.loads(r["record_authors"] or "[]")
        t_agree = int(titles_agree(r["btitle"], r["record_title"]))
        a = authors_agree(r["bauthors"], names)
        led.conn.execute("UPDATE candidate SET technical_ok=?, title_agree=?, author_agree=?, verified_at=? WHERE id=?",
                         (ok, t_agree, None if a is None else int(a), cfg.clock(), r["id"]))
        out["verified"] += 1
    led.conn.commit()
    # identical bytes used by several books = a generic placeholder slipped through
    led.conn.execute("UPDATE candidate SET shared_with=0")
    led.conn.execute("UPDATE candidate SET shared_with=(SELECT COUNT(DISTINCT gid) FROM candidate d WHERE d.sha256=candidate.sha256 AND d.state='downloaded') "
                     "WHERE state='downloaded'")
    led.conn.commit()
    for r in led.conn.execute("SELECT c.id, c.file, b.title, b.authors FROM candidate c JOIN book b ON b.gid=c.gid "
                              "WHERE c.state='downloaded' AND c.technical_ok=1 AND c.ocr_done=0").fetchall():
        if ocr_func is None:
            out["ocr_unavailable"] += 1; continue
        try:
            words = ocr_func(led.dir / r["file"], cfg.ocr_lang) if ocr_func is ocr_words else ocr_func(led.dir / r["file"])
        except Exception:
            out["ocr_unavailable"] += 1; continue
        score, author, ok = ocr_judge(r["title"], r["authors"], words, cfg.ocr_title_min)
        led.conn.execute("UPDATE candidate SET ocr_done=1, ocr_title_score=?, ocr_author_hit=?, ocr_pass=? WHERE id=?", (score, int(author), int(ok), r["id"]))
        led.conn.commit(); out["ocr_run"] += 1
    return out


# ---- phase 5: decide ----------------------------------------------------------------------------------------------
def decide_candidate(book, cand) -> tuple[str, str]:
    """-> (tier, reason) for one downloaded candidate.
    A  identifier-bound + record title AND author agree + picture passes the technical checks, is not shared with other
       books and its OCR text agrees with the book's title/author.   (the only tier the site will show)
    B  identifier-bound and technically fine, but something is missing: author unknown, OCR failed/unavailable.
    C  positive evidence against it: ISBN conflict, record title/author disagree, picture shared by several books."""
    if book["conflict"]:
        return "C", "isbn10_isbn13_conflict"
    if not cand["technical_ok"]:
        return "C", "image_failed_technical_check"
    if (cand["shared_with"] or 0) > 1:
        return "C", "identical_image_used_by_several_books"
    if not cand["title_agree"]:
        return "C", "record_title_disagrees"
    if cand["author_agree"] == 0:
        return "C", "record_author_disagrees"
    if cand["author_agree"] is None:
        return "B", "record_has_no_author_names"
    if not cand["ocr_done"]:
        return "B", "ocr_not_run"
    if not cand["ocr_pass"]:
        return "B", "ocr_text_does_not_confirm"
    return "A", "record_and_picture_text_agree"


def phase_decide(led: Ledger, cfg: JobConfig) -> dict:
    if cfg.mode == "record":
        return phase_decide_record(led, cfg)
    counts = {"A": 0, "B": 0, "C": 0, "D": 0}
    for b in led.conn.execute("SELECT * FROM book").fetchall():
        cands = led.conn.execute("SELECT * FROM candidate WHERE gid=? ORDER BY rank", (b["gid"],)).fetchall()
        has_id = bool(b["isbn10"] or b["isbn13"] or b["isbn13_derived"])
        best, tier, reason = None, "D", ""
        downloaded = [c for c in cands if c["state"] == "downloaded"]
        pending = [c for c in cands if c["state"] == "pending"]
        for c in downloaded:
            t, why = decide_candidate(b, c)
            if best is None or t < tier or (t == tier and best is None):
                best, tier, reason = c["id"], t, why
        if not downloaded:
            if not has_id:
                reason = "no_identifier"
            elif not cands:
                reason = "no_open_library_edition_with_a_cover_for_these_isbns"
            elif pending:
                reason = "undecided_download_pending_or_retrying"
            elif any(c["state"] == "exhausted" for c in cands):
                reason = "undecided_download_failed_after_all_retries"
            else:
                reason = "no_usable_image_at_source"
        led.conn.execute("UPDATE book SET tier=?, reason=?, best_candidate=?, decided_at=? WHERE gid=?", (tier, reason, best, cfg.clock(), b["gid"]))
        counts[tier] += 1
    led.conn.commit()
    return counts


# ---- phase 6: report ----------------------------------------------------------------------------------------------
def _pct(n, d):
    return None if not d else round(100.0 * n / d, 1)


def phase_report(led: Ledger, cfg: JobConfig) -> dict:
    total = led.conn.execute("SELECT COUNT(*) n FROM book").fetchone()["n"]
    tiers = {t: 0 for t in "ABCD"}
    for r in led.conn.execute("SELECT tier, COUNT(*) n FROM book GROUP BY tier"):
        tiers[r["tier"] or "D"] += r["n"]
    undecided = led.conn.execute("SELECT COUNT(*) n FROM book WHERE reason LIKE 'undecided%'").fetchone()["n"]
    reasons = {f'{r["tier"]}:{r["reason"]}': r["n"] for r in led.conn.execute("SELECT tier, reason, COUNT(*) n FROM book GROUP BY tier, reason ORDER BY n DESC")}
    states = {r["state"]: r["n"] for r in led.conn.execute("SELECT state, COUNT(*) n FROM candidate GROUP BY state")}
    nbytes = led.conn.execute("SELECT COALESCE(SUM(bytes),0) b FROM (SELECT DISTINCT sha256, bytes FROM candidate WHERE state='downloaded')").fetchone()["b"]
    next_retry = led.conn.execute("SELECT MIN(next_try_at) t FROM candidate WHERE state='pending' AND next_try_at>0").fetchone()["t"]
    with_cand = led.conn.execute("SELECT COUNT(DISTINCT gid) n FROM candidate").fetchone()["n"]
    downloaded_books = led.conn.execute("SELECT COUNT(DISTINCT gid) n FROM candidate WHERE state='downloaded'").fetchone()["n"]
    rep = {
        "books": total, "tiers": tiers,
        "pct_of_books": {t: _pct(n, total) for t, n in tiers.items()},
        "shown_on_site": tiers["A"], "pct_shown_of_books": _pct(tiers["A"], total),
        "hidden_or_placeholder": total - tiers["A"],
        "books_with_open_library_candidate": with_cand, "books_with_downloaded_image": downloaded_books,
        "pct_downloaded_of_books_with_candidate": _pct(downloaded_books, with_cand),
        "undecided_books": undecided, "reasons": reasons, "candidate_states": states,
        "downloaded_unique_bytes": nbytes, "next_retry_at": next_retry,
        "mode": cfg.mode,
        "note": ("Tier A = RECORD-level evidence only (ISBN-bound edition, title and author agree, cover id used by one book, size usable). "
                 "The picture has NOT been checked: no OCR and no visual review. The audit sample in review/ (images loaded from "
                 "Open Library by YOUR browser) is how that gets measured. A link is not evidence that the cover is the right one.")
                if cfg.mode == "record" else
                "Tier A = automated evidence only (ISBN-bound record agrees with the book + the picture's own text agrees). "
                "It is NOT a visual confirmation; the audit sample in review/ exists for that. A link or a download is not evidence.",
    }
    rd = led.dir / "review"; rd.mkdir(exist_ok=True)
    review = led.conn.execute("SELECT b.gid, b.title, b.authors, b.tier, b.reason, c.cover_id, c.file, c.ocr_title_score FROM book b "
                              "LEFT JOIN candidate c ON c.id=b.best_candidate WHERE b.tier IN ('B','C') AND c.id IS NOT NULL ORDER BY b.tier DESC, b.gid").fetchall()
    a_rows = led.conn.execute("SELECT b.gid, b.title, b.authors, b.tier, b.reason, c.cover_id, c.file, c.ocr_title_score FROM book b "
                              "JOIN candidate c ON c.id=b.best_candidate WHERE b.tier='A' ORDER BY b.gid").fetchall()
    rnd = random.Random(cfg.seed)
    sample = rnd.sample(a_rows, min(cfg.audit_sample, len(a_rows)))
    for name, rows in (("review_queue.csv", review), ("audit_sample_A.csv", sample)):
        with open(rd / name, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh); w.writerow(["goodreads_book_id", "title", "authors", "tier", "reason", "cover_id", "file", "ocr_title_score", "human_verdict"])
            for r in rows:
                w.writerow([r["gid"], r["title"], r["authors"], r["tier"], r["reason"], r["cover_id"], r["file"], r["ocr_title_score"], ""])
    from html import escape
    with open(rd / "index.html", "w", encoding="utf-8") as fh:
        fh.write("<meta charset='utf-8'><title>cover review</title><style>body{font:14px sans-serif}figure{display:inline-block;width:170px;margin:6px;vertical-align:top}img{width:160px}</style>")
        for label, rows in (("review queue (B/C)", review[:600]), ("audit sample of A", sample)):
            fh.write(f"<h2>{escape(label)} ({len(rows)})</h2>")
            for r in rows:
                src = f"../{r['file']}" if r["file"] else covermanifest.cover_url(r["cover_id"], "M")        # record mode: your browser loads it
                fh.write(f"<figure><img loading='lazy' referrerpolicy='no-referrer' src='{escape(src)}'><figcaption>#{r['gid']} {escape(r['title'] or '')}<br>{escape(r['authors'] or '')}<br>{r['tier']}: {escape(r['reason'] or '')}</figcaption></figure>")
    rep["review_queue_rows"] = len(review); rep["audit_sample_rows"] = len(sample)
    (led.dir / "report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    led.step("report", "done", now=cfg.clock())
    return rep


def format_report(rep: dict) -> str:
    n = rep["books"]
    lines = [f"books: {n}",
             f"tier A (shown on the site) : {rep['tiers']['A']:>6}  {rep['pct_of_books']['A']}% of books",
             f"tier B (hidden, likely)    : {rep['tiers']['B']:>6}  {rep['pct_of_books']['B']}% of books",
             f"tier C (hidden, disputed)  : {rep['tiers']['C']:>6}  {rep['pct_of_books']['C']}% of books",
             f"tier D (no cover)          : {rep['tiers']['D']:>6}  {rep['pct_of_books']['D']}% of books",
             f"  of D, undecided (download pending/retrying/failed): {rep['undecided_books']}",
             f"books with an Open Library candidate: {rep['books_with_open_library_candidate']}"]
    lines += ([] if rep.get("mode") == "record" else
              [f"  ({rep['books_with_downloaded_image']} downloaded = {rep['pct_downloaded_of_books_with_candidate']}% of them)",
               f"candidate states: {rep['candidate_states']}", f"unique image bytes on disk: {rep['downloaded_unique_bytes']}"])
    lines += [
             "reasons:"] + [f"  {k}: {v}" for k, v in rep["reasons"].items()] + [rep["note"]]
    return "\n".join(lines)


# ---- orchestration ------------------------------------------------------------------------------------------------
def run_job(cfg: JobConfig, books: list[dict] | None, editions_dump=None, authors_dump=None, provider=None, metadata=None,
            phases=PHASES, max_seconds=None, ocr_func=None, log=print, manifest_out=None) -> dict:
    """Run the requested phases in order.  Safe to interrupt at any point and to run again."""
    result = {}
    if cfg.mode not in ("record", "images"):
        raise JobError("mode must be 'record' or 'images'")
    if cfg.mode == "record":
        phases = tuple(p for p in phases if p not in ("fetch", "verify"))      # nothing is downloaded or looked at
    cfg.work_dir = Path(cfg.work_dir); cfg.work_dir.mkdir(parents=True, exist_ok=True)
    with Lock(cfg.work_dir):
        led = Ledger(cfg.work_dir)
        try:
            run_id = led.conn.execute("INSERT INTO run(started_at, phases) VALUES(?,?)", (cfg.clock(), ",".join(phases))).lastrowid
            led.conn.commit()
            if "plan" in phases:
                if books is None:
                    raise JobError("plan needs books (--books-csv)")
                result["plan"] = phase_plan(led, cfg, books); log(f"plan: {result['plan']}")
            if "index" in phases:
                if editions_dump:
                    result["index"] = phase_index(led, cfg, editions_dump, authors_dump); log(f"index: {result['index']}")
                else:
                    log("index: skipped (no --editions-dump)")
                result["candidates_created"] = build_candidates(led)
            if "metadata" in phases and metadata is not None:
                result["metadata"] = phase_metadata(led, cfg, metadata); log(f"metadata: {result['metadata']}")
            if "fetch" in phases:
                if provider is None:
                    log("fetch: network provider not enabled (no --network): nothing downloaded")
                result["fetch"] = phase_fetch(led, cfg, provider, metadata, max_seconds); log(f"fetch: {result['fetch']}")
            if "verify" in phases:
                result["verify"] = phase_verify(led, cfg, ocr_func); log(f"verify: {result['verify']}")
            if "decide" in phases:
                result["decide"] = phase_decide(led, cfg); log(f"decide: {result['decide']}")
            if "report" in phases:
                result["report"] = phase_report(led, cfg)
            if "export" in phases and manifest_out:
                result["export"] = phase_export(led, cfg, manifest_out); log(f"export: {result['export']}")
            led.conn.execute("UPDATE run SET finished_at=?, requests=?, outcome=? WHERE id=?",
                             (cfg.clock(), getattr(provider, "requests", 0), "complete", run_id))
            led.conn.commit()
        except KeyboardInterrupt:
            led.conn.commit(); result["interrupted"] = True
        finally:
            led.close()
    return result


# ---- resumable dump download (used only when the operator runs `cover-job download-dumps --network`) ---------------------
DUMP_URLS = {
    "editions": "https://openlibrary.org/data/ol_dump_editions_latest.txt.gz",
    "authors": "https://openlibrary.org/data/ol_dump_authors_latest.txt.gz",
    "covers_metadata": "https://openlibrary.org/data/ol_dump_covers_metadata_latest.txt.gz",
}
DUMP_HOSTS = ("openlibrary.org", "archive.org")


def download_resumable(url: str, dest: Path, session=None, allow_hosts=DUMP_HOSTS, allow_http=False, chunk=1 << 20, ua="Horoof-cover-job/1.0") -> dict:
    """GET with Range: continues a `.part` file, verifies the final size against Content-Range/Content-Length, renames atomically."""
    import requests
    s = session or requests.Session()
    dest = Path(dest); part = dest.with_suffix(dest.suffix + ".part")
    if dest.is_file():
        return {"status": "already_complete", "bytes": dest.stat().st_size}

    def ok(u):
        p = urlparse(u); h = (p.hostname or "").lower()
        return (p.scheme == "https" or (allow_http and p.scheme == "http")) and any(h == a or h.endswith("." + a) for a in allow_hosts)
    have = part.stat().st_size if part.exists() else 0
    cur = url
    for _ in range(5):
        if not ok(cur):
            raise JobError(f"host not allowed: {urlparse(cur).hostname}")
        r = s.get(cur, stream=True, allow_redirects=False, timeout=(10, 60), headers={"Range": f"bytes={have}-", "User-Agent": ua})
        if r.status_code in (301, 302, 303, 307, 308):
            cur = urljoin(cur, r.headers.get("Location", "")); continue
        break
    else:
        raise JobError("too many redirects")
    if r.status_code == 416:                                   # the part file is already the whole file
        part.replace(dest); return {"status": "completed_from_part", "bytes": dest.stat().st_size}
    if r.status_code == 200 and have:                           # server ignored Range: start over
        have = 0; part.unlink(missing_ok=True)
    elif r.status_code not in (200, 206):
        raise JobError(f"HTTP {r.status_code}")
    mode = "ab" if r.status_code == 206 else "wb"
    expected = None
    cr = r.headers.get("Content-Range", "")
    if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
        expected = int(cr.rsplit("/", 1)[1])
    elif r.headers.get("Content-Length", "").isdigit():
        expected = have + int(r.headers["Content-Length"]) if r.status_code == 206 else int(r.headers["Content-Length"])
    with open(part, mode) as fh:
        for c in r.iter_content(chunk):
            fh.write(c)
    size = part.stat().st_size
    if expected is not None and size != expected:
        return {"status": "incomplete", "bytes": size, "expected": expected}      # run again to continue
    part.replace(dest)
    return {"status": "downloaded", "bytes": size}
