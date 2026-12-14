"""Load a dataset folder into the SQLite database (idempotent: safe to re-run)."""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import pandas as pd

from ..db import set_setting
from ..ml import data as dataio
from ..ml.genres import GENRES, genres_for, infer_reading_level, top_clean_tags
from ..ml.goals import GOALS, compile_goals, score_goals
from ..ml.textutil import normalize_text

log = logging.getLogger(__name__)


class IngestError(RuntimeError):
    """The import was refused to protect existing data (message is safe to print)."""


def seed_reference_data(conn: sqlite3.Connection) -> None:
    """Genres and reading goals. Existing rows are kept so admin edits survive a re-ingest."""
    for i, (slug, ar, en, _aliases) in enumerate(GENRES, start=1):
        conn.execute("INSERT OR IGNORE INTO genres(id, slug, name_ar, name_en) VALUES (?,?,?,?)",
                     (i, slug, ar, en))
    for i, g in enumerate(GOALS, start=1):
        conn.execute(
            "INSERT OR IGNORE INTO reading_goals(id, slug, name_ar, name_en, description_ar, icon, keywords, tag_hints) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (i, g.slug, g.name_ar, g.name_en, g.description_ar, g.icon,
             json.dumps(list(g.keywords), ensure_ascii=False), json.dumps(list(g.tag_hints), ensure_ascii=False)),
        )
    conn.commit()


def load_goal_rows(conn: sqlite3.Connection) -> list[dict]:
    rows = []
    for r in conn.execute("SELECT * FROM reading_goals ORDER BY id"):
        d = dict(r)
        d["keywords"] = json.loads(d["keywords"] or "[]")
        d["tag_hints"] = json.loads(d["tag_hints"] or "[]")
        rows.append(d)
    return rows


def compute_goal_mappings(conn: sqlite3.Connection, book_ids: list[int] | None = None) -> int:
    """(Re)compute AUTO goal mappings from tags + title/description. MANUAL rows are never touched."""
    goals = load_goal_rows(conn)
    compiled = compile_goals(goals)
    goal_id = {g["slug"]: g["id"] for g in goals}

    if book_ids is None:
        books = conn.execute("SELECT id, title, description FROM books").fetchall()
    else:
        marks = ",".join("?" * len(book_ids))
        books = conn.execute(f"SELECT id, title, description FROM books WHERE id IN ({marks})", book_ids).fetchall()
    tags_by_book: dict[int, dict[str, int]] = {}
    for r in conn.execute("SELECT book_id, tag, count FROM book_tags"):
        tags_by_book.setdefault(r["book_id"], {})[r["tag"]] = r["count"]
    manual = {(r["book_id"], r["goal_id"]) for r in conn.execute(
        "SELECT book_id, goal_id FROM book_goal_mappings WHERE source = 'manual'")}

    inserts, written_ids = [], []
    for b in books:
        written_ids.append(b["id"])
        scored = score_goals(tags_by_book.get(b["id"], {}), f"{b['title']} {b['description']}", compiled=compiled)
        for slug, (score, evidence) in scored.items():
            gid = goal_id[slug]
            if score >= 0.05 and (b["id"], gid) not in manual:
                inserts.append((b["id"], gid, score, "auto", json.dumps(evidence, ensure_ascii=False)))
    conn.executemany("DELETE FROM book_goal_mappings WHERE book_id = ? AND source = 'auto'",
                     [(i,) for i in written_ids])
    conn.executemany(
        "INSERT OR REPLACE INTO book_goal_mappings(book_id, goal_id, score, source, evidence) VALUES (?,?,?,?,?)",
        inserts)
    conn.commit()
    return len(inserts)


def _clean_str(value) -> str:
    return "" if value is None or (isinstance(value, float) and pd.isna(value)) else str(value)


def ingest_dataset(conn: sqlite3.Connection, data_dir: str | Path, min_rating: int = 0) -> dict:
    """Validate -> clean -> write books/tags/genres/levels/goal mappings/dataset_ratings. Returns a report."""
    raw = dataio.load_raw(data_dir)
    inspection = dataio.inspect_dataset(raw)
    books, books_report = dataio.clean_books(raw.books)
    ratings, ratings_report = dataio.clean_ratings(raw.ratings, books["book_id"], min_rating=min_rating)
    tags_raw = dataio.tag_table(raw, books)
    source_kind = "sample" if raw.is_sample else "dataset"

    existing = conn.execute("SELECT source, COUNT(*) n FROM books GROUP BY source").fetchall()
    held = {r["source"] for r in existing if r["n"]} & {"sample", "dataset"}
    if held and (("sample" in held) != (source_kind == "sample")):
        raise IngestError(
            f"This database already holds {'synthetic sample' if 'sample' in held else 'real dataset'} books; "
            f"importing {'synthetic sample' if source_kind == 'sample' else 'real dataset'} data into it would overwrite "
            f"books with the same ids and mix the two. Use a separate database (HOROOF_DB) and artifact folder "
            f"(HOROOF_ARTIFACT_DIR) instead.")

    seed_reference_data(conn)
    genre_id = {r["slug"]: r["id"] for r in conn.execute("SELECT id, slug FROM genres")}

    book_rows, tag_rows, genre_rows = [], [], []
    for r in books.itertuples(index=False):
        tags = top_clean_tags(tags_raw.get(int(r.book_id), {}))
        genre_slugs = genres_for(tags, r.language_code)
        search = normalize_text(" ".join([r.title, r.authors, " ".join(t.replace("-", " ") for t in tags)]))
        year = None if pd.isna(r.original_publication_year) else int(r.original_publication_year)
        avg = None if pd.isna(r.average_rating) else float(r.average_rating)
        gr = None if pd.isna(r.goodreads_book_id) else int(r.goodreads_book_id)
        book_rows.append((int(r.book_id), gr, r.title, r.authors, _clean_str(r.description), r.language_code,
                          year, avg, int(r.ratings_count), r.image_url, infer_reading_level(tags),
                          source_kind, search, r.isbn, r.isbn13))
        tag_rows.extend((int(r.book_id), t, c) for t, c in tags.items())
        genre_rows.extend((int(r.book_id), genre_id[g]) for g in genre_slugs if g in genre_id)

    links = []
    if "link" in books.columns:
        links = [(str(u).strip(), int(b)) for b, u in zip(books["book_id"], books["link"])
                 if isinstance(u, str) and u.strip().startswith(("http://", "https://"))]
    ids = [(b[0],) for b in book_rows]
    with conn:
        conn.executemany(
            "INSERT INTO books(id, goodreads_book_id, title, authors, description, language_code, "
            "original_publication_year, average_rating, ratings_count, image_url, reading_level, source, search_text, "
            "isbn, isbn13) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET goodreads_book_id=excluded.goodreads_book_id, title=excluded.title, "
            "authors=excluded.authors, description=excluded.description, language_code=excluded.language_code, "
            "original_publication_year=excluded.original_publication_year, average_rating=excluded.average_rating, "
            "ratings_count=excluded.ratings_count, image_url=excluded.image_url, source=excluded.source, "
            "search_text=excluded.search_text, isbn=excluded.isbn, isbn13=excluded.isbn13, "
            "reading_level=CASE WHEN books.reading_level_source='manual' THEN books.reading_level "
            "ELSE excluded.reading_level END",
            book_rows)
        if links:
            conn.executemany("UPDATE books SET external_url=? WHERE id=?", links)
        conn.executemany("DELETE FROM book_tags WHERE book_id = ?", ids)
        conn.executemany("INSERT INTO book_tags(book_id, tag, count) VALUES (?,?,?)", tag_rows)
        conn.executemany("DELETE FROM book_genres WHERE book_id = ?", ids)
        conn.executemany("INSERT OR IGNORE INTO book_genres(book_id, genre_id) VALUES (?,?)", genre_rows)
        # imported dataset ratings are replaced wholesale; Horoof users' own ratings are untouched
        conn.execute("DELETE FROM dataset_ratings")
        conn.executemany("INSERT INTO dataset_ratings(dataset_user_id, book_id, rating) VALUES (?,?,?)",
                         ratings.itertuples(index=False, name=None))

    n_mappings = compute_goal_mappings(conn, [b[0] for b in book_rows])
    report = {
        "data_dir": str(data_dir), "source": raw.label, "kind": source_kind,
        "books": len(book_rows), "tags": len(tag_rows), "genre_links": len(genre_rows),
        "goal_mappings": n_mappings, "dataset_ratings": int(len(ratings)),
        "inspection": inspection, "books_cleaning": books_report, "ratings_cleaning": ratings_report,
        "notes": raw.notes,
    }
    set_setting(conn, "data_source_label", raw.label)
    set_setting(conn, "data_source_kind", source_kind)
    set_setting(conn, "ingest_report", json.dumps(report, ensure_ascii=False, default=str))
    set_setting(conn, "model_stale", "1")
    log.info("ingested %s books, %s dataset ratings from %s", len(book_rows), len(ratings), data_dir)
    return report


def backfill_isbn(conn: sqlite3.Connection, data_dir) -> dict:
    """Fill the ISBN columns of ALREADY imported dataset books from books.csv without touching ratings,
    tags or the trained model (no re-import, the model is not marked stale). Rows are matched by book id AND
    goodreads_book_id so a different file can never write onto the wrong book."""
    raw = dataio.load_raw(data_dir)
    if raw.is_sample:
        raise IngestError("The ISBN backfill is only meant for real dataset folders.")
    books, _ = dataio.clean_books(raw.books)
    updated = skipped = 0
    with conn:
        for r in books.itertuples(index=False):
            gid = None if pd.isna(r.goodreads_book_id) else int(r.goodreads_book_id)
            cur = conn.execute(
                "UPDATE books SET isbn=?, isbn13=? WHERE id=? AND source='dataset' AND goodreads_book_id IS ?",
                (r.isbn, r.isbn13, int(r.book_id), gid))
            updated += cur.rowcount
            skipped += 1 - cur.rowcount
    return {"updated": updated, "skipped_no_match": skipped,
            "with_isbn10": conn.execute("SELECT COUNT(*) FROM books WHERE isbn!=''").fetchone()[0],
            "with_isbn13": conn.execute("SELECT COUNT(*) FROM books WHERE isbn13!=''").fetchone()[0]}
