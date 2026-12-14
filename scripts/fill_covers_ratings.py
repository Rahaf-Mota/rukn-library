#!/usr/bin/env python3
"""Fill missing covers and ratings in data/khater/books.csv from the web.

Run it on a machine WITH internet access (it uses only the standard library):

    python scripts/fill_covers_ratings.py                 # covers + ratings, all books that miss one
    python scripts/fill_covers_ratings.py --limit 50      # try 50 books first
    python scripts/fill_covers_ratings.py --only covers   # or: --only ratings
    python scripts/fill_covers_ratings.py --dry-run       # look up and report, write nothing
    python scripts/fill_covers_ratings.py --db            # also update instance/khater/horoof.db

Sources
  * Google Books API  (cover = imageLinks, rating = averageRating / ratingsCount)
  * Open Library      (fallback cover = covers.openlibrary.org, rating = /works/<id>/ratings.json)

Rules (so the file never gets wrong data):
  * A volume is accepted only if its title matches the book's title (similarity >= --min-title-sim)
    and, when both sides have an author, the authors share at least one name token.
  * Nothing is guessed: if no source has a real rating, the cell stays empty.
  * A rating needs at least --min-ratings votes (default 1).
  * Existing covers / ratings are never overwritten.
  * YouTube audiobook chapters (source youtube_eslam_adel) are skipped: their titles are chapters,
    not books, so a title search would attach the wrong cover. Use --include-audio to override.
  * Resumable: answers are cached in data/khater/.fill_cache.json; re-running continues where it stopped.
  * The CSV is backed up to books.csv.bak before the first write.

Optional: set GOOGLE_BOOKS_API_KEY to get a much higher Google quota.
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
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSV_PATH = ROOT / "data" / "khater" / "books.csv"
CACHE_PATH = ROOT / "data" / "khater" / ".fill_cache.json"
DB_PATH = ROOT / "instance" / "khater" / "horoof.db"
AUDIO_SOURCE = "youtube_eslam_adel"
UA = "horoof-fill-covers/1.0 (graduation project; contact: owner)"

_TASHKEEL = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_NON_WORD = re.compile(r"[^\w\s]", re.UNICODE)
_AR_MAP = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"})


# ---------------------------------------------------------------- text helpers
def norm(s) -> str:
    s = unicodedata.normalize("NFKC", str(s or "")).lower()
    s = _TASHKEEL.sub("", s).translate(_AR_MAP)
    s = _NON_WORD.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def tokens(s) -> set[str]:
    return {t for t in norm(s).split() if len(t) > 1}


def title_sim(a, b) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    r = difflib.SequenceMatcher(None, a, b).ratio()
    if a in b or b in a:                       # "Title" vs "Title: a subtitle"
        r = max(r, 0.85)
    return r


def authors_agree(book_author, cand_authors) -> bool:
    ba = tokens(book_author)
    ca = tokens(" ".join(cand_authors or []))
    if not ba or not ca:
        return True                            # nothing to compare -> rely on the title
    return bool(ba & ca)


# ---------------------------------------------------------------- HTTP
def http_json(url: str, retries: int = 4, pause: float = 1.0):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(pause * (2 ** attempt) + 1)
                continue
            if e.code == 404:
                return None
            raise
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            time.sleep(pause * (2 ** attempt))
    return None


# ---------------------------------------------------------------- sources
def google_lookup(title, author, min_sim, key=None):
    q = f"intitle:{title}" + (f" inauthor:{author}" if author else "")
    params = {"q": q, "maxResults": 10, "printType": "books"}
    if key:
        params["key"] = key
    data = http_json("https://www.googleapis.com/books/v1/volumes?" + urllib.parse.urlencode(params))
    best, best_sim = None, 0.0
    for it in (data or {}).get("items", []) or []:
        info = it.get("volumeInfo", {})
        full_title = info.get("title", "") + (": " + info["subtitle"] if info.get("subtitle") else "")
        sim = max(title_sim(title, info.get("title")), title_sim(title, full_title))
        if sim < min_sim or not authors_agree(author, info.get("authors")):
            continue
        # prefer a volume that actually carries a cover / rating
        score = sim + (0.05 if info.get("imageLinks") else 0) + (0.05 if info.get("averageRating") else 0)
        if score > best_sim:
            best, best_sim = info, score
    if not best:
        return {}
    out = {}
    links = best.get("imageLinks") or {}
    img = links.get("thumbnail") or links.get("smallThumbnail")
    if img:
        img = re.sub(r"^http://", "https://", img)
        img = img.replace("&edge=curl", "")
        out["cover"] = img
    if best.get("averageRating") is not None:
        out["rating"] = float(best["averageRating"])
        out["votes"] = int(best.get("ratingsCount") or 0)
    return out


def openlibrary_lookup(title, author, min_sim):
    params = {"title": title, "limit": 8, "fields": "key,title,author_name,cover_i"}
    if author:
        params["author"] = author
    data = http_json("https://openlibrary.org/search.json?" + urllib.parse.urlencode(params))
    for d in (data or {}).get("docs", []) or []:
        if title_sim(title, d.get("title")) < min_sim or not authors_agree(author, d.get("author_name")):
            continue
        out = {}
        if d.get("cover_i"):
            out["cover"] = f"https://covers.openlibrary.org/b/id/{d['cover_i']}-L.jpg"
        if d.get("key"):
            rt = http_json(f"https://openlibrary.org{d['key']}/ratings.json")
            summ = (rt or {}).get("summary") or {}
            if summ.get("average") is not None and summ.get("count"):
                out["rating"] = float(summ["average"])
                out["votes"] = int(summ["count"])
        if out:
            return out
    return {}


def lookup(book, args, key):
    """Return {'cover','rating','votes'} for one book (only keys that were really found)."""
    title = (book.get("title") or "").strip()
    author = (book.get("author") or "").strip()
    out = {}
    g = google_lookup(title, author, args.min_title_sim, key)
    out.update(g)
    need_cover = "cover" not in out
    need_rating = "rating" not in out
    if need_cover or need_rating:
        o = openlibrary_lookup(title, author, args.min_title_sim)
        if need_cover and "cover" in o:
            out["cover"] = o["cover"]
        if need_rating and "rating" in o:
            out["rating"], out["votes"] = o["rating"], o["votes"]
    return out


# ---------------------------------------------------------------- main
def load_csv():
    with open(CSV_PATH, encoding="utf-8-sig", newline="") as f:
        rd = csv.DictReader(f)
        return rd.fieldnames, list(rd)


def save_csv(fields, rows):
    tmp = CSV_PATH.with_suffix(".csv.tmp")
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\r\n")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(CSV_PATH)


def apply(rows, cache, args):
    """Write cached answers into the rows. Returns (covers_added, ratings_added)."""
    nc = nr = 0
    for r in rows:
        hit = cache.get(r["id"])
        if not hit:
            continue
        if args.only in ("all", "covers") and not r.get("cover_url") and hit.get("cover"):
            r["cover_url"] = r["image_url"] = hit["cover"]
            nc += 1
        if (args.only in ("all", "ratings") and not r.get("rating") and hit.get("rating") is not None
                and hit.get("votes", 0) >= args.min_ratings):
            r["rating"] = r["average_rating"] = f"{hit['rating']:g}"
            nr += 1
    return nc, nr


def update_db(rows, cache, args):
    if not DB_PATH.exists():
        print(f"(skip db: {DB_PATH} not found)")
        return
    con = sqlite3.connect(DB_PATH)
    n = 0
    for r in rows:
        hit = cache.get(r["id"]) or {}
        if args.only in ("all", "covers") and hit.get("cover"):
            n += con.execute("UPDATE books SET image_url=? WHERE id=? AND (image_url IS NULL OR image_url='')",
                             (r["cover_url"], int(r["id"]))).rowcount
        if (args.only in ("all", "ratings") and hit.get("rating") is not None
                and hit.get("votes", 0) >= args.min_ratings):
            n += con.execute("UPDATE books SET average_rating=?, ratings_count=? WHERE id=? "
                             "AND (average_rating IS NULL OR average_rating=0)",
                             (hit["rating"], hit["votes"], int(r["id"]))).rowcount
    con.commit()
    con.close()
    print(f"db rows updated: {n}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", choices=("all", "covers", "ratings"), default="all")
    ap.add_argument("--limit", type=int, default=0, help="look up at most N books this run (0 = all)")
    ap.add_argument("--delay", type=float, default=0.3, help="seconds between books (default 0.3)")
    ap.add_argument("--min-title-sim", type=float, default=0.75)
    ap.add_argument("--min-ratings", type=int, default=1, help="minimum number of votes to accept a rating")
    ap.add_argument("--include-audio", action="store_true", help="also look up YouTube audiobook chapters")
    ap.add_argument("--db", action="store_true", help="also update instance/khater/horoof.db")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    key = os.environ.get("GOOGLE_BOOKS_API_KEY")

    fields, rows = load_csv()
    cache = json.loads(CACHE_PATH.read_text(encoding="utf-8")) if CACHE_PATH.exists() else {}

    todo = []
    for r in rows:
        if r["id"] in cache:
            continue
        if r.get("source") == AUDIO_SOURCE and not args.include_audio:
            continue
        wants_cover = args.only in ("all", "covers") and not r.get("cover_url")
        wants_rating = args.only in ("all", "ratings") and not r.get("rating")
        if (wants_cover or wants_rating) and r.get("title"):
            todo.append(r)
    if args.limit:
        todo = todo[: args.limit]
    print(f"books to look up: {len(todo)}  (already cached: {len(cache)})")

    try:
        for i, r in enumerate(todo, 1):
            cache[r["id"]] = lookup(r, args, key)        # {} = looked up, nothing trustworthy found
            if i % 25 == 0:
                CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
                print(f"  {i}/{len(todo)}")
            time.sleep(args.delay)
    except KeyboardInterrupt:
        print("\ninterrupted - progress is saved, re-run to continue")
    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    nc, nr = apply(rows, cache, args)
    miss_c = sum(1 for r in rows if not r.get("cover_url"))
    miss_r = sum(1 for r in rows if not r.get("rating"))
    print(f"covers added: {nc}   ratings added: {nr}")
    print(f"still without cover: {miss_c}   still without rating: {miss_r}")
    if args.dry_run:
        print("dry-run: nothing written")
        return 0
    bak = CSV_PATH.with_suffix(".csv.bak")
    if not bak.exists():
        shutil.copy2(CSV_PATH, bak)
    save_csv(fields, rows)
    print(f"wrote {CSV_PATH}")
    if args.db:
        update_db(rows, cache, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
