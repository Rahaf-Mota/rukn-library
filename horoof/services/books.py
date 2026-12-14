"""Book queries used by the web layer (cards, search, details)."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import re
import sqlite3

from ..ml.textutil import normalize_text
from . import altcovers, covermanifest
from . import covers as covers_svc
from ..i18n import N_, localized, t

PAGE_SIZE = 12

FORMAT_LABELS = {"audiobook": N_("سماعي"), "paper": N_("ورقي"), "ebook": N_("إلكتروني")}
_BOOK_FORMATS_CACHE: dict[int, str] | None = None


def _khater_formats() -> dict[int, str]:
    global _BOOK_FORMATS_CACHE
    if _BOOK_FORMATS_CACHE is not None:
        return _BOOK_FORMATS_CACHE
    csv_path = Path(__file__).resolve().parents[2] / "data" / "khater" / "books.csv"
    mapping: dict[int, str] = {}
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                raw_id = (row.get("book_id") or row.get("id") or "").strip()
                fmt = (row.get("format") or "").strip().lower()
                if raw_id.isdigit() and fmt in FORMAT_LABELS:
                    mapping[int(raw_id)] = fmt
    _BOOK_FORMATS_CACHE = mapping
    return mapping

MAX_PAGE = 100_000

# Covers: only the per-book Goodreads image URLs that ship in the Goodbooks-10k books.csv, and only when the id inside
# the URL is the book's own goodreads_book_id (the dataset's "nophoto" placeholder and anything else is rejected).
_COVER_RE = re.compile(r"^https://images\.gr-assets\.com/books/\d+[sml]/(\d+)\.jpg$")
COVER_HOSTS = ("https://images.gr-assets.com",)


_DIRECT_COVER_RE = re.compile(
    r"^https?://(?:is\d+-ssl\.mzstatic\.com/image/thumb/[^\s\"'<>]+|books\.google\.com/books/content\?[^\s\"'<>]+"
    r"|covers\.openlibrary\.org/b/id/\d+-[SML]\.jpg"
    r"|i\.ytimg\.com/vi/[\w-]{11}/(?:hq|mq|sd)?default\.jpg)$")


def direct_cover_for(image_url, source, goodreads_book_id):
    """(medium, large) cover URLs for library books whose cover is an Apple Books / Google Books / Open Library image
    or a YouTube video thumbnail, else None. Only these hosts are accepted (the CSP allows exactly them); http is
    upgraded to https."""
    if source != "dataset" or goodreads_book_id is not None or not image_url:
        return None
    u = str(image_url).strip()
    if not _DIRECT_COVER_RE.match(u):
        return None
    u = "https://" + u.split("://", 1)[1]
    if "mzstatic.com" in u:
        return re.sub(r"/\d+x\d+bb\.(jpg|png)$", r"/300x300bb.\1", u), re.sub(r"/\d+x\d+bb\.(jpg|png)$", r"/600x600bb.\1", u)
    if "covers.openlibrary.org" in u:
        return re.sub(r"-[SML]\.jpg$", "-M.jpg", u), re.sub(r"-[SML]\.jpg$", "-L.jpg", u)
    return u, u


def cover_url_for(image_url: str | None, goodreads_book_id, source: str | None = "dataset") -> str | None:
    """Return a valid cover URL when available so the browser can render it with placeholder fallback."""
    if not image_url:
        return None
    u = str(image_url).strip()
    if not u or u.lower() in {"nan", "none", "null"}:
        return None
    if goodreads_book_id is not None:
        m = _COVER_RE.match(u)
        if m and int(m.group(1)) == int(goodreads_book_id):
            return u
    if u.startswith(("https://", "http://")):
        return u
    return None


def goodreads_url_for(goodreads_book_id, source: str | None = "dataset") -> str | None:
    """The public Goodreads page of the book, built from the dataset's own Goodreads id (never from a title).
    Its availability is not checked."""
    if source != "dataset" or goodreads_book_id is None:
        return None
    return f"https://www.goodreads.com/book/show/{int(goodreads_book_id)}"


def _card_rows(conn, ids: list[int], user_id: int | None) -> dict[int, dict]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT id, title, authors, description, language_code, original_publication_year AS year, average_rating, "
        f"ratings_count, yt_stars, yt_cover_url, reading_level, goodreads_book_id, image_url, external_url, source, isbn, isbn13 "
        f"FROM books WHERE id IN ({marks})", ids).fetchall()
    formats_map = _khater_formats()
    cards = {}
    for r in rows:
        card = dict(r, genres=[], user_rating=None, is_favorite=False, status=None, is_hidden=False)
        fmt = formats_map.get(r["id"])
        card["format"] = fmt
        card["format_label"] = t(FORMAT_LABELS[fmt]) if fmt in FORMAT_LABELS else None
        card["cover_url"] = None
        card["_has_cover_source"] = covers_svc.has_candidates(card)
        card["_direct_cover"] = direct_cover_for(card["image_url"], card["source"], card["goodreads_book_id"])
        card.pop("image_url")
        raw_ext = card.pop("external_url", None)
        card["link"] = raw_ext.strip() if isinstance(raw_ext, str) and raw_ext.strip().startswith(("http://", "https://")) else None
        card["goodreads_url"] = goodreads_url_for(card["goodreads_book_id"], card["source"])
        cards[r["id"]] = card
    mode = _cover_config().get("COVER_MODE", "hotlink")
    status = covers_svc.statuses(conn, [i for i, c in cards.items() if c["_has_cover_source"]]) if mode == "server" else {}
    for i, c in cards.items():
        st = status.get(i)
        c["cover_basis"] = st["basis"] if st and st["status"] == "ok" else None
        c["cover_source"] = st["source"] if st and st["status"] == "ok" else None
        has_source = c.pop("_has_cover_source")
        c["cover_url"] = covers_svc.ROUTE.format(i) if has_source and mode == "server" and covers_svc.show_image(st) else None
    for r in conn.execute(
            f"SELECT bg.book_id, g.slug, g.name_ar, g.name_en FROM book_genres bg JOIN genres g ON g.id=bg.genre_id "
            f"WHERE bg.book_id IN ({marks}) ORDER BY g.id", ids):
        cards[r["book_id"]]["genres"].append({"slug": r["slug"], "name": localized(r["name_ar"], r["name_en"])})
    _attach_covers(conn, cards, marks, ids)
    if user_id is not None:
        args = [user_id, *ids]
        for r in conn.execute(f"SELECT book_id, rating FROM ratings WHERE user_id=? AND book_id IN ({marks})", args):
            cards[r["book_id"]]["user_rating"] = r["rating"]
        for r in conn.execute(f"SELECT book_id FROM favorites WHERE user_id=? AND book_id IN ({marks})", args):
            cards[r["book_id"]]["is_favorite"] = True
        for r in conn.execute(f"SELECT book_id FROM hidden_books WHERE user_id=? AND book_id IN ({marks})", args):
            cards[r["book_id"]]["is_hidden"] = True
        for r in conn.execute(f"SELECT book_id, status FROM reading_history WHERE user_id=? AND book_id IN ({marks})", args):
            cards[r["book_id"]]["status"] = r["status"]
    return cards


def _cover_config() -> dict:
    """Cover settings of the running app; code that runs outside an app (some tests/tools) gets the legacy server behaviour."""
    from flask import current_app, has_app_context
    return current_app.config if has_app_context() else {"COVER_MODE": "server"}


def _attach_covers(conn, cards: dict, marks: str, ids: list[int]) -> None:
    """cover_kind: 'original' (a tier-A Open Library cover shown from its own host, or the legacy server cache),
    'generated' (an AI alternative bucket image that really exists) or 'none'.  An original always wins."""
    cfg = _cover_config()
    mode = cfg.get("COVER_MODE", "hotlink")
    manifest = covermanifest.load(cfg["COVER_MANIFEST"]) if mode == "hotlink" and cfg.get("COVER_MANIFEST") else {}
    alt_dir = cfg.get("ALT_COVER_DIR")
    goals: dict[int, dict] = {}
    if alt_dir and altcovers.available(alt_dir):
        for r in conn.execute(f"SELECT m.book_id, g.slug, m.score FROM book_goal_mappings m JOIN reading_goals g ON g.id=m.goal_id "
                              f"WHERE m.book_id IN ({marks})", ids):
            goals.setdefault(r["book_id"], {})[r["slug"]] = r["score"]
    for i, c in cards.items():
        c.update(cover_kind="none", cover_url_l=None, cover_source_url=None, cover_alt_url=None, cover_image_checked=False)
        direct = c.pop("_direct_cover", None)
        entry = manifest.get(int(c["goodreads_book_id"])) if c["source"] == "dataset" and c.get("goodreads_book_id") is not None else None
        if entry and alt_dir:                                      # kept only as the browser-side fallback if the original fails to load
            p = altcovers.pick([g["slug"] for g in c["genres"]], goals.get(i, {}), c.get("goodreads_book_id") or i, alt_dir)
            if p:
                c["cover_alt_url"] = f"/alt-covers/{p['file']}"
        if entry:
            c.update(cover_kind="original", cover_url=covermanifest.cover_url(entry["cover_id"], "M"),
                     cover_url_l=covermanifest.cover_url(entry["cover_id"], "L"),
                     cover_source_url=covermanifest.edition_url(entry["edition_key"]), cover_image_checked=entry["image_checked"])
        elif c.get("cover_url"):                                   # legacy server mode
            c.update(cover_kind="original", cover_url_l=c["cover_url"])
        elif direct and mode == "hotlink":                         # library book with an Apple Books / Google Books cover
            c.update(cover_kind="original", cover_url=direct[0], cover_url_l=direct[1])
        else:
            c["cover_url"] = None
            pick = altcovers.pick([g["slug"] for g in c["genres"]], goals.get(i, {}),
                                  c.get("goodreads_book_id") or i, alt_dir) if alt_dir else None
            if pick:
                c.update(cover_kind="generated", cover_alt_url=f"/alt-covers/{pick['file']}")


def cards_for(conn, ids: list[int], user_id: int | None) -> list[dict]:
    """Cards in the order of `ids`; ids that no longer exist in the database are silently skipped."""
    by_id = _card_rows(conn, list(ids), user_id)
    return [by_id[i] for i in ids if i in by_id]


def get_book(conn, book_id: int, user_id: int | None):
    cards = cards_for(conn, [book_id], user_id)
    if not cards:
        return None
    card = cards[0]
    card["tags"] = [r["tag"] for r in conn.execute(
        "SELECT tag FROM book_tags WHERE book_id=? ORDER BY count DESC LIMIT 12", (book_id,))]
    card["goals"] = [
        {"slug": r["slug"], "name": localized(r["name_ar"], r["name_en"]), "score": r["score"], "source": r["source"],
         "evidence": json.loads(r["evidence"] or "[]")}
        for r in conn.execute(
            "SELECT g.slug, g.name_ar, g.name_en, m.score, m.source, m.evidence FROM book_goal_mappings m "
            "JOIN reading_goals g ON g.id=m.goal_id WHERE m.book_id=? AND m.score>=0.25 ORDER BY m.score DESC", (book_id,))]
    stats = conn.execute("SELECT COUNT(*) n, AVG(rating) a FROM ratings WHERE book_id=?", (book_id,)).fetchone()
    card["horoof_ratings"] = stats["n"]
    card["horoof_avg"] = None if stats["a"] is None else round(stats["a"], 2)
    return card


# ---- search filters ---------------------------------------------------------------------------
# ORDER BY text is chosen from this fixed table by key; user input is never put into SQL text.
SEARCH_SORTS = {
    "popular": (N_("الأكثر شعبية"), "b.ratings_count DESC, b.average_rating DESC, b.id"),
    "rating": (N_("الأعلى تقييمًا"), "(b.average_rating IS NULL), b.average_rating DESC, b.ratings_count DESC, b.id"),
    "newest": (N_("الأحدث نشرًا"), "(b.original_publication_year IS NULL), b.original_publication_year DESC, b.ratings_count DESC, b.id"),
    "oldest": (N_("الأقدم نشرًا"), "(b.original_publication_year IS NULL), b.original_publication_year ASC, b.ratings_count DESC, b.id"),
    "title": (N_("العنوان (أ-ي)"), "b.title COLLATE NOCASE, b.id"),
}
SEARCH_MIN_RATINGS = (3.0, 3.5, 4.0, 4.5)
YEAR_LIMITS = (-3000, 2100)          # original_publication_year is a nullable INTEGER (NULL = unknown); BC years are negative


def parse_search_filters(args) -> tuple[dict, list[str]]:
    """Validate the optional search filters from a query string. Returns (clean filters, problems).
    A bad value is ignored (never an error page) and reported in `problems` as a short code."""
    problems: list[str] = []
    sort = (args.get("sort") or "popular").strip()
    if sort not in SEARCH_SORTS:
        problems.append("sort"); sort = "popular"
    min_rating = None
    raw = (args.get("min_rating") or "").strip()
    if raw:
        try:
            v = float(raw)
        except ValueError:
            v = None
        if v is not None and v == v and v in SEARCH_MIN_RATINGS:       # v == v rejects NaN
            min_rating = v
        else:
            problems.append("min_rating")
    years = {}
    for key in ("year_from", "year_to"):
        raw = (args.get(key) or "").strip()
        years[key] = None
        if raw:
            try:
                v = int(raw)
            except ValueError:
                v = None
            if v is not None and YEAR_LIMITS[0] <= v <= YEAR_LIMITS[1]:
                years[key] = v
            else:
                problems.append(key)
    if years["year_from"] is not None and years["year_to"] is not None and years["year_from"] > years["year_to"]:
        years["year_from"], years["year_to"] = years["year_to"], years["year_from"]
        problems.append("year_swapped")
    return {"sort": sort, "min_rating": min_rating, **years}, problems


def has_search_filters(f: dict) -> bool:
    return f.get("min_rating") is not None or f.get("year_from") is not None or f.get("year_to") is not None


def search_books(conn, query: str, genre: str | None, page: int, user_id: int | None, *, sort: str = "popular",
                 min_rating: float | None = None, year_from: int | None = None, year_to: int | None = None) -> dict:
    """Every query word must appear in the normalised title/authors/tags. Parameterised LIKE, escaped wildcards.
    Optional filters combine with AND; books without a rating / year never match a rating / year filter."""
    words = normalize_text(query).split()[:8]
    where, args = ["1=1"], []
    for w in words:
        where.append("b.search_text LIKE ? ESCAPE '\\'")
        args.append("%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    if min_rating is not None:
        where.append("b.average_rating >= ?"); args.append(float(min_rating))
    if year_from is not None:
        where.append("b.original_publication_year >= ?"); args.append(int(year_from))
    if year_to is not None:
        where.append("b.original_publication_year <= ?"); args.append(int(year_to))
    join = ""
    if genre:
        join = "JOIN book_genres bg ON bg.book_id=b.id JOIN genres g ON g.id=bg.genre_id AND g.slug=?"
        args = [genre] + args
    order = SEARCH_SORTS.get(sort, SEARCH_SORTS["popular"])[1]
    sql_where = " AND ".join(where)
    total = conn.execute(f"SELECT COUNT(DISTINCT b.id) n FROM books b {join} WHERE {sql_where}", args).fetchone()["n"]
    page = min(max(1, page), MAX_PAGE)          # a huge page number must not overflow SQLite's integer OFFSET
    ids = [r["id"] for r in conn.execute(
        f"SELECT DISTINCT b.id FROM books b {join} WHERE {sql_where} "
        f"ORDER BY {order} LIMIT ? OFFSET ?",
        args + [PAGE_SIZE, (page - 1) * PAGE_SIZE])]
    return {"cards": cards_for(conn, ids, user_id), "total": total, "page": page,
            "pages": max(1, -(-total // PAGE_SIZE))}


def popular_ids(conn, n: int = 8) -> list[int]:
    return [r["id"] for r in conn.execute(
        "SELECT id FROM books ORDER BY ratings_count DESC, average_rating DESC LIMIT ?", (n,))]


def user_shelf(conn, user_id: int, kind: str, limit: int = 60) -> list[dict]:
    queries = {
        "favorites": "SELECT book_id FROM favorites WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
        "read": "SELECT book_id FROM reading_history WHERE user_id=? AND status='read' ORDER BY updated_at DESC LIMIT ?",
        "reading": "SELECT book_id FROM reading_history WHERE user_id=? AND status='reading' ORDER BY updated_at DESC LIMIT ?",
        "want": "SELECT book_id FROM reading_history WHERE user_id=? AND status='want' ORDER BY updated_at DESC LIMIT ?",
        "rated": "SELECT book_id FROM ratings WHERE user_id=? ORDER BY updated_at DESC LIMIT ?",
        "hidden": "SELECT book_id FROM hidden_books WHERE user_id=? ORDER BY created_at DESC, book_id DESC LIMIT ?",
    }
    ids = [r["book_id"] for r in conn.execute(queries[kind], (user_id, limit))]
    return cards_for(conn, ids, user_id)


def reading_timeline(conn, user_id: int, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM ("
        " SELECT 'rating' kind, r.book_id, b.title, r.rating detail, r.updated_at at FROM ratings r JOIN books b ON b.id=r.book_id WHERE r.user_id=?"
        " UNION ALL SELECT 'status', h.book_id, b.title, h.status, h.updated_at FROM reading_history h JOIN books b ON b.id=h.book_id WHERE h.user_id=?"
        " UNION ALL SELECT 'favorite', f.book_id, b.title, '', f.created_at FROM favorites f JOIN books b ON b.id=f.book_id WHERE f.user_id=?"
        ") ORDER BY at DESC LIMIT ?", (user_id, user_id, user_id, limit)).fetchall()
    return [dict(r) for r in rows]


def goals_and_genres(conn) -> tuple[list[dict], list[dict]]:
    goals = [dict(r) for r in conn.execute("SELECT slug, name_ar, name_en, description_ar, icon FROM reading_goals ORDER BY id")]
    genres = [dict(r) for r in conn.execute("SELECT slug, name_ar, name_en FROM genres ORDER BY id")]
    for x in goals:
        x["name"] = localized(x["name_ar"], x["name_en"])      # display names in the page language
        x["description"] = t(x["description_ar"])
    for x in genres:
        x["name"] = localized(x["name_ar"], x["name_en"])
    return goals, genres


def site_counts(conn: sqlite3.Connection) -> dict:
    one = lambda sql: conn.execute(sql).fetchone()[0]
    return {"books": one("SELECT COUNT(*) FROM books"), "users": one("SELECT COUNT(*) FROM users"),
            "ratings": one("SELECT COUNT(*) FROM ratings"), "dataset_ratings": one("SELECT COUNT(*) FROM dataset_ratings"),
            "favorites": one("SELECT COUNT(*) FROM favorites"), "reads": one("SELECT COUNT(*) FROM reading_history WHERE status='read'")}
