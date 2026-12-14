"""Authentic book covers: matched by an identifier, fetched once by the SERVER, validated and cached on disk.

Candidate sources for a real (dataset) book, in priority order; each is matched to the book by an identifier and is
never guessed:
  1. goodreads_id : the per-book image URL that ships in the dataset, only if the id inside the URL is the book's own
                    goodreads_book_id (the dataset's "nophoto" placeholder is rejected);
  2. isbn13       : Open Library cover for the book's checksum-valid ISBN-13;
  3. isbn10       : Open Library cover for the book's checksum-valid ISBN-10.
An image is accepted only if it downloads over https from an allowed host, is a real JPEG/PNG/GIF of sensible size and
proportions. Nothing generated is ever presented as a cover. If every source fails the book keeps the Horoof placeholder.
Network trouble is recorded as 'error' (retried later) and never as 'missing', and a circuit breaker stops the site from
hammering a source that is down.
"""
from __future__ import annotations

import io
import logging
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
from PIL import Image

log = logging.getLogger(__name__)

ROUTE = "/covers/{}"
_GR_RE = re.compile(r"^https://images\.gr-assets\.com/books/\d+[sml]/(\d+)\.jpg$")
ALLOWED_SUFFIXES = ("gr-assets.com", "openlibrary.org", "archive.org")     # also checked on every redirect hop
MAX_BYTES = 1_500_000
MIN_W, MIN_H = 60, 80
RATIO = (0.35, 1.2)                      # width/height of a plausible book cover
TTL_MISSING = 30 * 86400
TTL_ERROR = 15 * 60
FORMATS = {"JPEG": ("jpg", "image/jpeg"), "PNG": ("png", "image/png"), "GIF": ("gif", "image/gif")}

_slots = threading.BoundedSemaphore(4)   # at most 4 simultaneous outbound requests
_breaker = {"errors": 0, "open_until": 0.0}
_lock = threading.Lock()


def candidates(row) -> list[tuple[str, str, str]]:
    """[(basis, source, url)] for a books row (dict-like with source, goodreads_book_id, image_url, isbn, isbn13)."""
    if row["source"] != "dataset":
        return []
    out = []
    gid, url = row["goodreads_book_id"], (row["image_url"] or "").strip()
    m = _GR_RE.match(url)
    if gid is not None and m and int(m.group(1)) == int(gid):
        out.append(("goodreads_id", "goodreads", url))
    for basis, key in (("isbn13", "isbn13"), ("isbn10", "isbn")):
        if row[key]:
            out.append((basis, "openlibrary", f"https://covers.openlibrary.org/b/isbn/{row[key]}-L.jpg?default=false"))
    return out


def has_candidates(row) -> bool:
    return bool(candidates(row))


def cover_dir(config) -> Path:
    d = Path(config["COVER_DIR"]); d.mkdir(parents=True, exist_ok=True)
    return d


def _host_ok(url: str) -> bool:
    p = urlparse(url)
    h = (p.hostname or "").lower()
    return p.scheme == "https" and any(h == s or h.endswith("." + s) for s in ALLOWED_SUFFIXES)


class Transient(Exception):
    """The source could not be reached or answered with a server-side problem (try again later)."""


def validate_image(data: bytes):
    """-> (ext, mime, width, height) or None if the bytes are not an acceptable cover image."""
    try:
        img = Image.open(io.BytesIO(data)); img.verify()
        img = Image.open(io.BytesIO(data))
        fmt, (w, h) = img.format, img.size
    except Exception:
        return None
    if fmt not in FORMATS or w < MIN_W or h < MIN_H or not (RATIO[0] <= w / h <= RATIO[1]):
        return None
    return (*FORMATS[fmt], w, h)


def fetch(url: str, session=None):
    """Download one candidate. Returns bytes, or None if the source definitely does not have it. Raises Transient."""
    if not _host_ok(url):
        return None
    s = session or requests
    cur = url
    try:
        for _ in range(4):                                   # manual redirects so every hop is host-checked
            r = s.get(cur, timeout=(3, 6), stream=True, allow_redirects=False, headers={"User-Agent": "Horoof/1.0 (book covers; cached)"})
            if r.status_code in (301, 302, 303, 307, 308):
                cur = requests.compat.urljoin(cur, r.headers.get("Location", ""))
                if not _host_ok(cur):          # not proof that the cover does not exist: keep it retryable and visible in the log
                    raise Transient(f"redirect to a host that is not allowed: {urlparse(cur).hostname}")
                continue
            if r.status_code in (404, 410):
                return None
            if r.status_code != 200:
                raise Transient(f"HTTP {r.status_code}")
            if not (r.headers.get("Content-Type", "").lower().startswith("image/")):
                return None
            data = b""
            for chunk in r.iter_content(65536):
                data += chunk
                if len(data) > MAX_BYTES:
                    return None
            return data
        return None
    except requests.RequestException as exc:
        raise Transient(type(exc).__name__)


def _breaker_open() -> bool:
    return time.time() < _breaker["open_until"]


def _note(ok: bool) -> None:
    with _lock:
        if ok:
            _breaker["errors"] = 0
        else:
            _breaker["errors"] += 1
            if _breaker["errors"] >= 4:
                _breaker["open_until"] = time.time() + 300
                _breaker["errors"] = 0
                log.warning("cover sources unreachable: pausing external cover requests for 5 minutes")


def reset_breaker() -> None:
    with _lock:
        _breaker.update(errors=0, open_until=0.0)


def _row(conn, book_id):
    return conn.execute("SELECT id, source, goodreads_book_id, image_url, isbn, isbn13 FROM books WHERE id=?", (book_id,)).fetchone()


def _store(conn, book_id, status, basis="", source="", info=None, file="", size=0):
    w, h = (info[2], info[3]) if info else (None, None)
    conn.execute(
        "INSERT INTO cover_cache(book_id, status, basis, source, width, height, bytes, file, checked_at) VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(book_id) DO UPDATE SET status=excluded.status, basis=excluded.basis, source=excluded.source, width=excluded.width, "
        "height=excluded.height, bytes=excluded.bytes, file=excluded.file, checked_at=excluded.checked_at",
        (book_id, status, basis, source, w, h, size, file, int(time.time())))
    conn.commit()


def resolve(conn, config, book_id: int, fetcher=None, now=None, force=False):
    """Return (path, mime) of the cached verified cover, fetching it once if needed; None if there is no authentic cover."""
    now = now or time.time()
    fetcher = fetcher or fetch
    row = _row(conn, book_id)
    if row is None:
        return None
    cands = candidates(row)
    if not cands:
        return None
    cache = conn.execute("SELECT * FROM cover_cache WHERE book_id=?", (book_id,)).fetchone()
    folder = cover_dir(config)
    if cache:
        if cache["status"] == "ok" and (folder / cache["file"]).is_file():
            return folder / cache["file"], FORMATS_BY_EXT[cache["file"].rsplit(".", 1)[-1]]
        if cache["status"] == "missing" and not force and now - cache["checked_at"] < TTL_MISSING:
            return None
        if cache["status"] == "error" and not force and now - cache["checked_at"] < TTL_ERROR:
            return None
    if _breaker_open():
        return None
    transient = False
    with _slots:
        for basis, src, url in cands:
            try:
                data = fetcher(url)
            except Transient as exc:
                transient = True; _note(False)
                log.info("cover source unreachable for book %s (%s): %s", book_id, src, exc)
                continue
            _note(True)
            if data is None:
                continue
            info = validate_image(data)
            if info is None:
                continue
            name = f"{book_id}.{info[0]}"
            tmp = folder / (name + ".part")
            tmp.write_bytes(data); tmp.replace(folder / name)
            _store(conn, book_id, "ok", basis, src, info, name, len(data))
            return folder / name, info[1]
    _store(conn, book_id, "error" if transient else "missing")
    return None


FORMATS_BY_EXT = {ext: mime for ext, mime in FORMATS.values()}


def statuses(conn, ids) -> dict[int, dict]:
    ids = list(ids)
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    return {r["book_id"]: dict(r) for r in conn.execute(
        f"SELECT book_id, status, basis, source, checked_at FROM cover_cache WHERE book_id IN ({marks})", ids)}


def show_image(status_row, now=None) -> bool:
    """Should a page render the <img>? Yes unless the server already knows there is no authentic cover."""
    if status_row is None:
        return True
    if status_row["status"] == "missing":
        return (now or time.time()) - status_row["checked_at"] >= TTL_MISSING
    return True


def summary(conn) -> dict:
    """Counts for the admin diagnostics (books with at least one identifier-matched candidate vs. what was actually checked)."""
    cands = 0
    for r in conn.execute("SELECT id, source, goodreads_book_id, image_url, isbn, isbn13 FROM books WHERE source='dataset'"):
        cands += 1 if has_candidates(r) else 0
    by = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) n FROM cover_cache GROUP BY status")}
    srcs = {f'{r["source"]}/{r["basis"]}': r["n"] for r in conn.execute(
        "SELECT source, basis, COUNT(*) n FROM cover_cache WHERE status='ok' GROUP BY source, basis")}
    total = conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
    last = conn.execute("SELECT MAX(checked_at) FROM cover_cache").fetchone()[0]
    return {"books": total, "with_candidate": cands, "ok": by.get("ok", 0), "missing": by.get("missing", 0),
            "error": by.get("error", 0), "unchecked": max(0, cands - sum(by.values())), "ok_by_source": srcs,
            "last_checked": last}


def pending_ids(conn, recheck_missing=False, limit=None) -> list[int]:
    """Books worth a network check, most-rated first: they have at least one identifier-matched source AND are not
    already settled. 'ok' is never re-fetched; 'error' (unreachable) is always retried; 'missing' only on request."""
    skip = ("ok",) if recheck_missing else ("ok", "missing")
    done = {r["book_id"] for r in conn.execute(
        f"SELECT book_id FROM cover_cache WHERE status IN ({','.join('?' * len(skip))})", skip)}
    out = []
    for r in conn.execute("SELECT id, source, goodreads_book_id, image_url, isbn, isbn13 FROM books WHERE source='dataset' "
                          "ORDER BY ratings_count DESC, id"):
        if r["id"] not in done and has_candidates(r):
            out.append(r["id"])
            if limit is not None and len(out) >= limit:
                break
    return out


def verify_many(conn, config, ids, sleep=0.3, fetcher=None, progress=None, force=True) -> dict:
    """Batch check (manage.py verify-covers): sequential and polite, one book at a time with a pause. Counts what really
    happened to each book in THIS run. Stops early (aborted=True) when the sources are unreachable, so nothing is
    recorded as 'missing' because of a network problem."""
    out = {"ok": 0, "missing": 0, "error": 0, "no_candidate": 0, "skipped_breaker": 0, "aborted": False}
    for n, bid in enumerate(ids, 1):
        row = _row(conn, bid)
        if row is None or not has_candidates(row):
            out["no_candidate"] += 1; continue
        if _breaker_open():
            out["skipped_breaker"] = len(ids) - n + 1; out["aborted"] = True
            break
        resolve(conn, config, bid, fetcher=fetcher, force=force)
        st = conn.execute("SELECT status FROM cover_cache WHERE book_id=?", (bid,)).fetchone()
        out[st["status"] if st else "error"] += 1
        if progress and n % 50 == 0:
            progress(n, out)
        if sleep:
            time.sleep(sleep)
    return out


def shared_images(config) -> dict:
    """Identical image bytes used by several books usually mean a source's generic 'no cover' picture slipped through.
    Returns {groups: n, books: n, largest: n} over the cached files (no network)."""
    import hashlib
    by_hash: dict[str, int] = {}
    for f in Path(config["COVER_DIR"]).glob("*.*"):
        if f.suffix in (".jpg", ".png", ".gif"):
            h = hashlib.sha256(f.read_bytes()).hexdigest()
            by_hash[h] = by_hash.get(h, 0) + 1
    shared = [n for n in by_hash.values() if n > 1]
    return {"groups": len(shared), "books": sum(shared), "largest": max(shared, default=0)}


# ---- coverage report (read-only; no network) -----------------------------------------------------------------------
BOOK_FIELDS = "id, source, goodreads_book_id, image_url, isbn, isbn13"


def _pct(n: int, d: int):
    return None if not d else round(100.0 * n / d, 1)


def candidate_report(rows) -> dict:
    """Candidates only (works on any iterable of book dicts, e.g. a CSV): how many books HAVE an identifier-matched cover
    source. It says nothing about whether that source still serves an image, or whether the image is the right one."""
    total = dataset = with_c = 0
    by_basis: dict[str, int] = {}
    for r in rows:
        total += 1
        if r["source"] != "dataset":
            continue
        dataset += 1
        c = candidates(r)
        if c:
            with_c += 1
            key = "+".join(b for b, _, _ in c)
            by_basis[key] = by_basis.get(key, 0) + 1
    return {"books": total, "dataset_books": dataset, "with_candidate": with_c, "without_candidate": dataset - with_c,
            "pct_with_candidate_of_dataset_books": _pct(with_c, dataset), "candidate_sources": by_basis}


def coverage_report(conn, config) -> dict:
    """Every book falls into exactly ONE bucket (the buckets add up to the number of books):

      passed_checks   a cover was downloaded, its file is on disk, it still re-validates as a cover image (type, size,
                      proportions) and its bytes are not shared with other books, and it came from an identifier-matched source
      suspect         downloaded but NOT trusted: file missing from disk / no longer a valid cover image / identical bytes
                      used by several books (typical of a generic "no cover" picture)
      missing         checked, and no source had a cover
      error           checked but undecided (source unreachable, retried later)
      unchecked       has an identifier-matched candidate but was never checked
      no_candidate    dataset book with no identifier-matched cover source at all
      not_dataset     user-added / sample book (never gets a fetched cover)

    'passed_checks' means the AUTOMATED checks passed. Nothing here compares the picture with the book visually."""
    folder = Path(config["COVER_DIR"])
    try:
        cache = {r["book_id"]: r for r in conn.execute("SELECT book_id, status, basis, source, file FROM cover_cache")}
        has_cache = True
    except Exception:                                    # database from before migration 004
        cache, has_cache = {}, False
    buckets = {k: 0 for k in ("passed_checks", "suspect", "missing", "error", "unchecked", "no_candidate", "not_dataset")}
    suspect = {"file_missing_on_disk": 0, "not_a_valid_cover_image": 0, "identical_image_shared_by_several_books": 0}
    ok_books: list[tuple[str, str, str]] = []            # (digest, source/basis, book id) of verified-looking downloads
    downloaded = 0
    import hashlib
    for b in conn.execute(f"SELECT {BOOK_FIELDS} FROM books ORDER BY id"):
        if b["source"] != "dataset":
            buckets["not_dataset"] += 1; continue
        if not candidates(b):
            buckets["no_candidate"] += 1; continue
        c = cache.get(b["id"])
        if c is None:
            buckets["unchecked"] += 1
        elif c["status"] == "missing":
            buckets["missing"] += 1
        elif c["status"] == "error":
            buckets["error"] += 1
        elif c["status"] == "ok":
            f = folder / c["file"] if c["file"] else None
            if f is None or not f.is_file():
                buckets["suspect"] += 1; suspect["file_missing_on_disk"] += 1; continue
            downloaded += 1
            data = f.read_bytes()
            if validate_image(data) is None:
                buckets["suspect"] += 1; suspect["not_a_valid_cover_image"] += 1; continue
            ok_books.append((hashlib.sha256(data).hexdigest(), f'{c["source"]}/{c["basis"]}', b["id"]))
        else:
            buckets["unchecked"] += 1
    count = {}
    for d, _, _ in ok_books:
        count[d] = count.get(d, 0) + 1
    passed_by = {}
    for d, sb, _ in ok_books:
        if count[d] > 1:
            buckets["suspect"] += 1; suspect["identical_image_shared_by_several_books"] += 1
        else:
            buckets["passed_checks"] += 1; passed_by[sb] = passed_by.get(sb, 0) + 1
    total = sum(buckets.values())
    dataset = total - buckets["not_dataset"]
    cand = dataset - buckets["no_candidate"]
    checked = buckets["passed_checks"] + buckets["suspect"] + buckets["missing"] + buckets["error"]
    counts = dict(buckets, books=total, dataset_books=dataset, with_candidate=cand, downloaded=downloaded, checked=checked)
    no_trusted = total - buckets["passed_checks"]
    return {
        "counts": counts, "suspect_reasons": suspect, "passed_by_source": passed_by,
        "no_trusted_cover": no_trusted,
        "denominators": {"of_books": total, "of_dataset_books": dataset, "of_candidates": cand},
        "pct_of_books": {k: _pct(counts[k], total) for k in (*buckets, "with_candidate", "downloaded", "checked")}
                        | {"no_trusted_cover": _pct(no_trusted, total)},
        "pct_of_dataset_books": {"with_candidate": _pct(cand, dataset), "no_candidate": _pct(buckets["no_candidate"], dataset)},
        "pct_of_candidates": {k: _pct(counts[k], cand) for k in ("checked", "unchecked", "downloaded", "passed_checks",
                                                                 "suspect", "missing", "error")},
        "cover_cache_table": has_cache,
        "note": "passed_checks = automated checks only (identifier-matched source, valid image, not shared); no visual comparison "
                "with the book was done. A link or a download status is not evidence that the cover matches.",
    }
