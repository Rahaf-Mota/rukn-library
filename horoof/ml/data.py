"""Dataset loading, validation, inspection and cleaning (no database access here).

The loader targets the Goodbooks-10k file layout (the Goodreads data used by the
cited paper's repository), but never assumes a file or column exists before
checking it. Optional pieces (tags, descriptions) degrade gracefully and the
limitation is reported instead of being invented.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

REQUIRED_FILES = {
    "books.csv": {"book_id", "title"},
    "ratings.csv": {"user_id", "book_id", "rating"},
}
OPTIONAL_FILES = {
    "book_tags.csv": {"goodreads_book_id", "tag_id", "count"},
    "tags.csv": {"tag_id", "tag_name"},
}
BOOK_TEXT_COLUMNS = ["authors", "description", "language_code", "image_url"]


def clean_isbn10(value) -> str:
    """A checksum-valid ISBN-10, or '' when unavailable. The Goodbooks-10k CSV lost leading zeros
    (e.g. '439023483' for 0439023483), so up to 9 digits are zero-padded before the check-digit test.
    Nothing is guessed: a value that still fails the check digit is dropped."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return ""
    if isinstance(value, (float, np.floating)) and float(value).is_integer():
        value = int(value)          # pandas reads an all-numeric ISBN column as float ("439023483.0")
    s = str(value).strip().upper().replace("-", "")
    if re.fullmatch(r"\d{1,9}|\d{0,8}X", s):
        s = s.zfill(10)
    if not re.fullmatch(r"\d{9}[\dX]", s):
        return ""
    total = sum((10 - i) * (10 if ch == "X" else int(ch)) for i, ch in enumerate(s))
    return s if total % 11 == 0 else ""


def clean_isbn13(value) -> str:
    """A checksum-valid ISBN-13, or ''. The CSV stores ISBN-13 as a float, which corrupted most values
    (their last digits were rounded), so only values that pass the check digit AS GIVEN are kept; none is repaired."""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return ""
    try:
        s = str(int(float(value))) if not isinstance(value, str) else value.strip().replace("-", "")
    except ValueError:
        return ""
    if not re.fullmatch(r"\d{13}", s):
        return ""
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(s[:12]))
    return s if (10 - total % 10) % 10 == int(s[12]) else ""


class DatasetError(ValueError):
    """Raised when a required file or column is missing or unusable."""


@dataclass
class RawDataset:
    books: pd.DataFrame
    ratings: pd.DataFrame
    book_tags: pd.DataFrame | None
    tags: pd.DataFrame | None
    data_dir: Path
    info: dict = field(default_factory=dict)   # contents of data_source.json, if any
    notes: list[str] = field(default_factory=list)

    @property
    def is_sample(self) -> bool:
        return self.info.get("kind") == "sample"

    @property
    def label(self) -> str:
        return self.info.get("name") or self.data_dir.name


def _read_csv(path: Path, required: set[str]) -> pd.DataFrame:
    try:
        frame = pd.read_csv(path)
    except Exception as exc:  # pandas raises several exception types
        raise DatasetError(f"Could not read {path.name}: {exc}") from exc
    missing = required - set(frame.columns)
    if missing:
        raise DatasetError(f"{path.name} is missing required columns: {sorted(missing)}")
    return frame


def load_raw(data_dir: str | Path) -> RawDataset:
    data_dir = Path(data_dir)
    if not data_dir.is_dir():
        raise DatasetError(f"Data folder not found: {data_dir}")
    for name in REQUIRED_FILES:
        if not (data_dir / name).exists():
            raise DatasetError(
                f"{name} not found in {data_dir}. Run `python manage.py download` for the real dataset "
                f"or `python manage.py sample` for the labelled sample."
            )
    books = _read_csv(data_dir / "books.csv", REQUIRED_FILES["books.csv"])
    ratings = _read_csv(data_dir / "ratings.csv", REQUIRED_FILES["ratings.csv"])

    notes: list[str] = []
    book_tags = tags = None
    if (data_dir / "book_tags.csv").exists() and (data_dir / "tags.csv").exists():
        book_tags = _read_csv(data_dir / "book_tags.csv", OPTIONAL_FILES["book_tags.csv"])
        tags = _read_csv(data_dir / "tags.csv", OPTIONAL_FILES["tags.csv"])
    else:
        notes.append("book_tags.csv/tags.csv not found: content features use title and authors only.")
    if "description" not in books.columns:
        notes.append("books.csv has no description column: descriptions are empty "
                     "(the original Goodbooks-10k has none); tags carry the content signal.")

    info: dict = {}
    info_path = data_dir / "data_source.json"
    if info_path.exists():
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
        except ValueError:
            notes.append("data_source.json is not valid JSON and was ignored.")
    return RawDataset(books, ratings, book_tags, tags, data_dir, info, notes)


def inspect_dataset(raw: RawDataset) -> dict:
    """Schema, size, missing values, duplicates and rating scale of the raw files."""
    b, r = raw.books, raw.ratings
    rating_num = pd.to_numeric(r["rating"], errors="coerce")
    per_user = r.groupby("user_id").size()
    per_book = r.groupby("book_id").size()
    n_users, n_books = r["user_id"].nunique(), r["book_id"].nunique()
    report = {
        "data_dir": str(raw.data_dir),
        "source": raw.label,
        "is_sample": raw.is_sample,
        "books": {
            "rows": int(len(b)),
            "columns": list(map(str, b.columns)),
            "dtypes": {str(c): str(t) for c, t in b.dtypes.items()},
            "missing": {str(c): int(v) for c, v in b.isnull().sum().items() if v},
            "duplicate_book_ids": int(b["book_id"].duplicated().sum()),
        },
        "ratings": {
            "rows": int(len(r)),
            "users": int(n_users),
            "books_rated": int(n_books),
            "missing_values": int(r[["user_id", "book_id", "rating"]].isnull().sum().sum()),
            "duplicate_user_book_pairs": int(r.duplicated(["user_id", "book_id"]).sum()),
            "rating_min": None if rating_num.dropna().empty else float(rating_num.min()),
            "rating_max": None if rating_num.dropna().empty else float(rating_num.max()),
            "rating_counts": {str(k): int(v) for k, v in rating_num.value_counts().sort_index().items()},
            "share_below_4": float((rating_num < 4).mean()) if len(rating_num) else None,
            "density": float(len(r) / (n_users * n_books)) if n_users and n_books else None,
            "ratings_per_user_median": float(per_user.median()) if len(per_user) else None,
            "ratings_per_book_median": float(per_book.median()) if len(per_book) else None,
            "ratings_for_unknown_books": int((~r["book_id"].isin(b["book_id"])).sum()),
        },
        "tags_available": raw.book_tags is not None,
        "notes": list(raw.notes),
    }
    return report


def clean_books(books: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Validate and normalise the books table. Original rows are never edited in place."""
    df = books.copy()
    report = {"input_rows": int(len(df))}

    df["book_id"] = pd.to_numeric(df["book_id"], errors="coerce")
    df["title"] = df["title"].astype("string").str.strip()
    bad = df["book_id"].isnull() | df["title"].isnull() | (df["title"] == "")
    report["dropped_missing_id_or_title"] = int(bad.sum())
    df = df[~bad].copy()
    df["book_id"] = df["book_id"].astype(int)

    dup = df["book_id"].duplicated(keep="first")
    report["dropped_duplicate_ids"] = int(dup.sum())
    df = df[~dup].copy()

    for col in BOOK_TEXT_COLUMNS:
        if col not in df.columns:
            df[col] = ""
        df[col] = df[col].fillna("").astype(str).str.strip()
    for col, fn in (("isbn", clean_isbn10), ("isbn13", clean_isbn13)):
        df[col] = df[col].map(fn) if col in df.columns else ""
    if "goodreads_book_id" not in df.columns:
        df["goodreads_book_id"] = np.nan
    df["goodreads_book_id"] = pd.to_numeric(df["goodreads_book_id"], errors="coerce")

    for col in ("original_publication_year", "average_rating", "ratings_count"):
        if col not in df.columns:
            df[col] = np.nan
        df[col] = pd.to_numeric(df[col], errors="coerce")
    invalid_avg = (df["average_rating"] < 0) | (df["average_rating"] > 5)
    report["invalid_average_rating_set_null"] = int(invalid_avg.sum())
    df.loc[invalid_avg, "average_rating"] = np.nan
    df["ratings_count"] = df["ratings_count"].fillna(0).clip(lower=0).astype(int)

    report["isbn10_kept"] = int((df["isbn"] != "").sum())
    report["isbn13_kept"] = int((df["isbn13"] != "").sum())
    report["output_rows"] = int(len(df))
    return df.reset_index(drop=True), report


def clean_ratings(
    ratings: pd.DataFrame,
    valid_book_ids,
    min_rating: int = 0,
) -> tuple[pd.DataFrame, dict]:
    """Keep integer ratings in 1..5 for known books, one rating per (user, book).

    ``min_rating`` is OPTIONAL. The cited paper keeps only ratings >= 4
    (68.89% of rows); we leave everything by default because low ratings are
    informative negative feedback. See docs/DATASET.md for the trade-off.
    """
    df = ratings[["user_id", "book_id", "rating"]].copy()
    report = {"input_rows": int(len(df))}
    for col in df.columns:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    missing = df.isnull().any(axis=1)
    report["dropped_missing_values"] = int(missing.sum())
    df = df[~missing]

    non_integral = df["rating"] != df["rating"].round()
    out_of_range = ~df["rating"].between(1, 5)
    invalid = non_integral | out_of_range
    report["dropped_invalid_rating"] = int(invalid.sum())
    df = df[~invalid]

    unknown = ~df["book_id"].isin(set(valid_book_ids))
    report["dropped_unknown_book"] = int(unknown.sum())
    df = df[~unknown]

    dup = df.duplicated(["user_id", "book_id"], keep="last")
    report["dropped_duplicate_pairs"] = int(dup.sum())
    df = df[~dup]

    if min_rating and min_rating > 1:
        low = df["rating"] < min_rating
        report["dropped_below_min_rating"] = int(low.sum())
        report["min_rating_threshold"] = int(min_rating)
        df = df[~low]
    else:
        report["dropped_below_min_rating"] = 0
        report["min_rating_threshold"] = 0

    df = df.astype({"user_id": int, "book_id": int, "rating": int})
    report["output_rows"] = int(len(df))
    report["kept_fraction"] = round(report["output_rows"] / report["input_rows"], 4) if report["input_rows"] else None
    return df.reset_index(drop=True), report


def tag_table(raw: RawDataset, books: pd.DataFrame) -> dict[int, dict[str, int]]:
    """book_id -> {raw_tag_name: count} using Goodbooks' goodreads_book_id join. Empty if no tag files."""
    if raw.book_tags is None or raw.tags is None or "goodreads_book_id" not in books.columns:
        return {}
    merged = raw.book_tags.merge(raw.tags, on="tag_id", how="inner")
    gr_to_book = (
        books.dropna(subset=["goodreads_book_id"])
        .assign(goodreads_book_id=lambda d: d["goodreads_book_id"].astype(int))
        .set_index("goodreads_book_id")["book_id"]
    )
    merged = merged[merged["goodreads_book_id"].isin(gr_to_book.index)]
    out: dict[int, dict[str, int]] = {}
    for gr_id, tag, count in zip(merged["goodreads_book_id"], merged["tag_name"], merged["count"]):
        book_id = int(gr_to_book[int(gr_id)])
        bucket = out.setdefault(book_id, {})
        bucket[str(tag)] = bucket.get(str(tag), 0) + int(count)
    return out
