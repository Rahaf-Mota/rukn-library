"""Original covers shown straight from Open Library: the cover manifest.

The manifest is a JSON file written by `manage.py cover-job export` (never by the web app). It maps a book's
goodreads_book_id to the Open Library COVER ID of an edition that was matched through the book's own ISBN (tier A, see
services/coverjob.py).  The server never downloads or stores a cover in this mode: the visitor's browser loads the image
from covers.openlibrary.org (the use Open Library's Covers API guidelines describe).

Tier A is record-level evidence only (ISBN-bound edition, title/author agree, the cover id belongs to one book, size known
to be usable).  The picture itself has NOT been checked by OCR or by eye; entries say so (`image_checked: false`).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

VERSION = 1
HOST = "https://covers.openlibrary.org"
SIZES = {"S", "M", "L"}
EDITION_KEY = re.compile(r"^/books/OL\d{1,12}M$")
MAX_COVER_ID = 10 ** 10
_cache: dict[str, tuple] = {}


def cover_url(cover_id: int, size: str = "M") -> str:
    """`?default=false` makes a missing cover answer 404 (the page then keeps its placeholder) instead of a blank image."""
    if size not in SIZES or not isinstance(cover_id, int) or isinstance(cover_id, bool) or not 0 < cover_id < MAX_COVER_ID:
        raise ValueError("bad cover id or size")
    return f"{HOST}/b/id/{cover_id}-{size}.jpg?default=false"


def edition_url(edition_key: str) -> str | None:
    return f"https://openlibrary.org{edition_key}" if isinstance(edition_key, str) and EDITION_KEY.match(edition_key) else None


def _clean(entry) -> dict | None:
    """Only tier A with a sane cover id is accepted; anything else in the file is ignored."""
    if not isinstance(entry, dict) or entry.get("tier") != "A":
        return None
    cid = entry.get("cover_id")
    if not isinstance(cid, int) or isinstance(cid, bool) or not 0 < cid < MAX_COVER_ID:
        return None
    key = entry.get("edition_key")
    return {"cover_id": cid, "edition_key": key if edition_url(key) else None,
            "isbn": str(entry.get("isbn") or "")[:17], "image_checked": bool(entry.get("image_checked", False))}


def load(path) -> dict[int, dict]:
    """{goodreads_book_id: entry}.  Cached by (mtime, size); a missing, unreadable or foreign-version file gives {}."""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return {}
    sig = (st.st_mtime_ns, st.st_size)
    hit = _cache.get(str(p))
    if hit and hit[0] == sig:
        return hit[1]
    out: dict[int, dict] = {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and doc.get("version") == VERSION and isinstance(doc.get("entries"), dict):
            for k, v in doc["entries"].items():
                e = _clean(v)
                if e is not None and str(k).isdigit():
                    out[int(k)] = e
    except (OSError, ValueError):
        out = {}
    _cache[str(p)] = (sig, out)
    return out


def lookup(path, goodreads_book_id) -> dict | None:
    if goodreads_book_id is None:
        return None
    try:
        return load(path).get(int(goodreads_book_id))
    except (TypeError, ValueError):
        return None
