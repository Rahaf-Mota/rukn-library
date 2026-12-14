#!/usr/bin/env python3
"""List the books that have no displayable cover and look for one in open sources.

Run it on a computer with Internet access (it needs the `requests` package, already in requirements.txt):

    python scripts/fetch_missing_covers.py --contact you@example.com            # inventory + search, writes reports only
    python scripts/fetch_missing_covers.py --contact you@example.com --apply    # ...and save the covers it found

Sources, tried in this order for each book (the first accepted match wins):
  1. google       the book's own Google Books record (its id is in the store link): exact, no guessing.
  2. itunes       Apple's public Search API (audiobooks / e-books).
  3. openlibrary  Open Library search (cover id).
  4. youtube      OPT-IN (--youtube): thumbnail of the YouTube video the book links to. It is the video's picture,
                  not the printed cover, and belongs to the uploader.

A candidate from itunes / openlibrary is accepted ONLY when its title and its author match the book; a wrong cover is
worse than none. Everything it finds is listed with the score in reports/covers_found.csv so you can review it.

It never overwrites an existing cover, writes only with --apply (after saving .bak copies), is polite to the servers
(a pause between requests) and resumable: results are cached in reports/covers_cache.json, so after an interruption
simply run the same command again.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

ROOT = Path(__file__).resolve().parent.parent

# The covers the site can display (the same hosts as horoof/web/common.py's CSP and services/books.py's direct_cover_for)
DISPLAYABLE = re.compile(
    r"^https?://(?:is\d+-ssl\.mzstatic\.com/image/thumb/[^\s\"'<>]+"
    r"|books\.google\.com/books/content\?[^\s\"'<>]+"
    r"|covers\.openlibrary\.org/b/id/\d+-[SML]\.jpg"
    r"|i\.ytimg\.com/vi/[\w-]{11}/(?:hq|mq|sd)?default\.jpg)$")

NOISE = ("كتاب صوتي", "كتاب مسموع", "مسموع", "unabridged", "abridged", "audiobook", "audio book")
_DIACRITICS = re.compile("[\u064b-\u065f\u0670\u0640]")


class FetchError(Exception):
    """Network / server problem: the book is retried on the next run (it is NOT recorded as 'not found')."""


# --------------------------------------------------------------------------- text matching
def normalize(text: str) -> str:
    s = (text or "").lower()
    for n in NOISE:
        s = s.replace(n, " ")
    s = _DIACRITICS.sub("", s)
    s = re.sub("[أإآٱ]", "ا", s).replace("ى", "ي").replace("ة", "ه")
    s = re.sub(r"[^\w\s]|_", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def title_score(a: str, b: str) -> float:
    """0..1. Equal-ish titles score high; one title fully inside the other counts only when it is long enough."""
    a, b = normalize(a), normalize(b)
    if not a or not b:
        return 0.0
    ratio = difflib.SequenceMatcher(None, a, b).ratio()
    ta, tb = a.split(), b.split()
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if short and set(short) <= set(long_) and len(" ".join(short)) >= 8 and len(long_) - len(short) <= 3:
        ratio = max(ratio, 0.9)
    return ratio


def _tokens(author: str) -> set[str]:
    return {t for t in normalize(author).split() if len(t) >= 3}


def author_matches(book_author: str, candidates) -> bool | None:
    """True / False, or None when the book has no usable author (then only a near-exact title is accepted)."""
    mine = _tokens(book_author)
    if not mine:
        return None
    for cand in candidates or []:
        theirs = _tokens(cand)
        if not theirs:
            continue
        overlap = {m for m in mine if any(m == t or difflib.SequenceMatcher(None, m, t).ratio() >= 0.85 for t in theirs)}
        if len(overlap) >= min(2, len(mine), len(theirs)):
            return True
    return False


def accept(book: dict, cand_title: str, cand_authors) -> float | None:
    """Score if this candidate is the same book, else None."""
    score = title_score(book["title"], cand_title)
    who = author_matches(book["author"], cand_authors)
    if who is True and score >= 0.88:
        return round(score, 3)
    if who is None and score >= 0.95:
        return round(score, 3)
    return None


# --------------------------------------------------------------------------- HTTP
class Http:
    def __init__(self, contact: str, delays: dict, timeout: float = 20.0):
        import requests                                        # imported here so the tests can run without a network
        self.s = requests.Session()
        self.s.headers["User-Agent"] = f"RuqnCoverTool/1.0 (book catalogue; contact: {contact or 'not given'})"
        self.delays, self.timeout, self.last = delays, timeout, {}

    def get_json(self, url: str, host_key: str):
        wait = self.delays.get(host_key, 1.0) - (time.monotonic() - self.last.get(host_key, 0.0))
        if wait > 0:
            time.sleep(wait)
        last_exc = None
        for attempt in range(3):
            try:
                r = self.s.get(url, timeout=self.timeout)
                self.last[host_key] = time.monotonic()
                if r.status_code == 404:
                    return None
                if r.status_code in (403, 429) or r.status_code >= 500:
                    last_exc = FetchError(f"HTTP {r.status_code} from {urlparse(url).netloc}")
                    time.sleep(5 * (attempt + 1))
                    continue
                r.raise_for_status()
                return r.json()
            except (ValueError, OSError) as exc:                # includes requests' exceptions and bad JSON
                last_exc = FetchError(f"{type(exc).__name__}: {exc}")
                time.sleep(2 * (attempt + 1))
        raise last_exc or FetchError("unknown error")


# --------------------------------------------------------------------------- providers
def google_by_id(book, http, opts):
    m = re.search(r"books\.google\.[^/]+/books\?(?:[^#]*&)?id=([\w-]{6,20})", book["link"] or "")
    if not m:
        return None
    vid = m.group(1)
    data = http.get_json(f"https://www.googleapis.com/books/v1/volumes/{vid}", "google")
    links = ((data or {}).get("volumeInfo") or {}).get("imageLinks") or {}
    if not (links.get("thumbnail") or links.get("smallThumbnail")):
        return None
    url = f"https://books.google.com/books/content?id={vid}&printsec=frontcover&img=1&zoom=1&source=gbs_api"
    return url, (data["volumeInfo"].get("title") or ""), 1.0


def itunes(book, http, opts):
    audio = book["format"] == "audiobook"
    media = "audiobook" if audio else "ebook"
    first_author = re.split(r"\s*[|,،&]\s*", book["author"] or "")[0]
    term = quote(f"{book['title']} {first_author}".strip())
    for country in opts["itunes_countries"]:
        data = http.get_json(f"https://itunes.apple.com/search?term={term}&media={media}&entity={media}"
                             f"&country={country}&limit=6", "itunes")
        for r in (data or {}).get("results", []):
            art = r.get("artworkUrl100") or ""
            if not DISPLAYABLE.match(art) or "mzstatic.com" not in art:
                continue
            name = r.get("trackName") or r.get("collectionName") or ""
            score = accept(book, name, [r.get("artistName") or ""])
            if score is not None:
                return art, name, score
    return None


def openlibrary(book, http, opts):
    first_author = re.split(r"\s*[|,،&]\s*", book["author"] or "")[0]
    q = f"https://openlibrary.org/search.json?title={quote(book['title'])}&limit=6&fields=title,author_name,cover_i"
    if first_author:
        q += f"&author={quote(first_author)}"
    data = http.get_json(q, "openlibrary")
    for d in (data or {}).get("docs", []):
        if not d.get("cover_i"):
            continue
        score = accept(book, d.get("title") or "", d.get("author_name") or [])
        if score is not None:
            return f"https://covers.openlibrary.org/b/id/{int(d['cover_i'])}-M.jpg", d.get("title") or "", score
    return None


def youtube(book, http, opts):
    u = urlparse(book["link"] or "")
    vid = None
    if u.netloc.endswith("youtube.com"):
        vid = (parse_qs(u.query).get("v") or [None])[0]
    elif u.netloc == "youtu.be":
        vid = u.path.strip("/")
    if vid and re.fullmatch(r"[\w-]{11}", vid):
        return f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg", "(video thumbnail)", 1.0
    return None


PROVIDERS = {"google": google_by_id, "itunes": itunes, "openlibrary": openlibrary, "youtube": youtube}


# --------------------------------------------------------------------------- data
def load_books(db_path: Path, csv_path: Path | None):
    extra = {}
    if csv_path and csv_path.is_file():
        with csv_path.open(encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                key = row.get("book_id") or row.get("id")
                if key not in (None, ""):
                    extra[int(key)] = {"format": row.get("format") or "", "source": row.get("source") or ""}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    books = []
    for r in conn.execute("SELECT id, title, authors, language_code, image_url, external_url FROM books ORDER BY id"):
        e = extra.get(r["id"], {})
        books.append({"id": r["id"], "title": r["title"] or "", "author": r["authors"] or "",
                      "language": r["language_code"] or "", "image_url": r["image_url"] or "",
                      "link": r["external_url"] or "", "format": e.get("format", ""), "source": e.get("source", "")})
    conn.close()
    return books


def missing_only(books):
    return [b for b in books if not DISPLAYABLE.match(b["image_url"].strip())]


def write_csv(path: Path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:       # utf-8-sig: Excel opens Arabic correctly
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def load_cache(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_cache(path: Path, cache: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=0), encoding="utf-8")
    os.replace(tmp, path)


def apply_to_db(db_path: Path, found: dict) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(db_path, db_path.with_name(db_path.name + f".bak-{stamp}"))
    conn = sqlite3.connect(db_path)
    n = 0
    with conn:
        for bid, entry in found.items():
            cur = conn.execute("UPDATE books SET image_url=? WHERE id=? AND (image_url IS NULL OR TRIM(image_url)='')",
                               (entry["url"], int(bid)))
            n += cur.rowcount
    conn.close()
    return n


def apply_to_csv(csv_path: Path, found: dict) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(csv_path, csv_path.with_name(csv_path.name + f".bak-{stamp}"))
    with csv_path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        fields = list(reader.fieldnames or [])
        rows = list(reader)
    n = 0
    for row in rows:
        key = row.get("book_id") or row.get("id")
        entry = found.get(str(key))
        if entry and not (row.get("cover_url") or "").strip().startswith("http"):
            for col in ("cover_url", "image_url"):
                if col in row:
                    row[col] = entry["url"]
            n += 1
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    return n


# --------------------------------------------------------------------------- main
def main(argv=None, http=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", default=os.environ.get("HOROOF_DB") or str(ROOT / "instance" / "khater" / "horoof.db"))
    ap.add_argument("--csv", default=str(ROOT / "data" / "khater" / "books.csv"))
    ap.add_argument("--report-dir", default=str(ROOT / "reports"))
    ap.add_argument("--contact", default="", help="your e-mail, put in the User-Agent (Open Library asks for it)")
    ap.add_argument("--providers", default="google,itunes,openlibrary")
    ap.add_argument("--youtube", action="store_true", help="also use YouTube thumbnails for books that link to a video")
    ap.add_argument("--itunes-countries", default="eg,sa")
    ap.add_argument("--only-format", choices=("audiobook", "paper", "ebook"))
    ap.add_argument("--limit", type=int, default=0, help="stop after N books (0 = all)")
    ap.add_argument("--retry-none", action="store_true", help="search again for books earlier recorded as 'not found'")
    ap.add_argument("--apply", action="store_true", help="save the covers into the database and books.csv (with .bak copies)")
    args = ap.parse_args(argv)

    db_path, csv_path, rdir = Path(args.db), Path(args.csv), Path(args.report_dir)
    if not db_path.is_file():
        sys.exit(f"database not found: {db_path}")
    books = load_books(db_path, csv_path)
    miss = missing_only(books)
    write_csv(rdir / "missing_covers.csv", ["id", "title", "author", "format", "language", "source", "store_link"],
              [[b["id"], b["title"], b["author"], b["format"], b["language"], b["source"], b["link"]] for b in miss])
    print(f"books: {len(books)} | without a displayable cover: {len(miss)}  -> {rdir / 'missing_covers.csv'}")

    names = [p.strip() for p in args.providers.split(",") if p.strip()]
    if args.youtube and "youtube" not in names:
        names.append("youtube")
    unknown = [p for p in names if p not in PROVIDERS]
    if unknown:
        sys.exit(f"unknown provider(s): {unknown}")
    opts = {"itunes_countries": [c.strip() for c in args.itunes_countries.split(",") if c.strip()]}
    todo = [b for b in miss if not args.only_format or b["format"] == args.only_format]
    cache_path = rdir / "covers_cache.json"
    cache = load_cache(cache_path)
    http = http or Http(args.contact, {"itunes": 3.2, "openlibrary": 1.0, "google": 0.5})

    done = 0
    try:
        for b in todo:
            prev = cache.get(str(b["id"]))
            if prev and (prev["status"] == "found" or (prev["status"] == "none" and not args.retry_none
                                                        and set(names) <= set(prev.get("tried", [])))):
                continue                    # already answered (a 'not found' is searched again only with a NEW source)
            if args.limit and done >= args.limit:
                break
            result, had_error = None, False
            for name in names:
                try:
                    result = PROVIDERS[name](b, http, opts)
                except FetchError as exc:
                    had_error = True
                    print(f"  [{b['id']}] {name}: {exc}")
                    continue
                if result:
                    cache[str(b["id"])] = {"status": "found", "url": result[0], "provider": name,
                                           "matched_title": result[1], "score": result[2]}
                    break
            else:
                if not had_error:
                    cache[str(b["id"])] = {"status": "none", "tried": names}
            done += 1
            save_cache(cache_path, cache)
            if done % 25 == 0:
                print(f"  ...{done} books searched, {sum(1 for v in cache.values() if v['status'] == 'found')} covers found")
    except KeyboardInterrupt:
        print("\ninterrupted: progress is saved, run the same command to continue")

    found = {k: v for k, v in cache.items() if v["status"] == "found"}
    by_id = {str(b["id"]): b for b in books}
    write_csv(rdir / "covers_found.csv", ["id", "title", "author", "cover_url", "provider", "matched_title", "score"],
              [[k, by_id[k]["title"], by_id[k]["author"], v["url"], v["provider"], v["matched_title"], v["score"]]
               for k, v in found.items() if k in by_id])
    still = [b for b in miss if str(b["id"]) not in found]
    write_csv(rdir / "covers_unresolved.csv", ["id", "title", "author", "format", "store_link"],
              [[b["id"], b["title"], b["author"], b["format"], b["link"]] for b in still])
    print(f"found: {len(found)} | still without a cover: {len(still)}  (reports in {rdir})")
    if args.apply and found:
        n_db = apply_to_db(db_path, found)
        n_csv = apply_to_csv(csv_path, found) if csv_path.is_file() else 0
        print(f"saved: {n_db} books in the database, {n_csv} rows in books.csv (the .bak files are the originals)")
    elif found:
        print("nothing was saved (dry run). Check reports/covers_found.csv, then run again with --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
