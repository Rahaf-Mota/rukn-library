"""Which data the running site is allowed to show (real vs synthetic) and a safe diagnostics summary."""
from __future__ import annotations

from pathlib import Path

from .. import db
from ..i18n import N_, t

EXPECTED_KIND = {"real": "dataset", "demo": "sample"}
USER_MESSAGES = {
    "real": (N_("بيانات الكتب الحقيقية غير متاحة"), N_("الموقع مضبوط على عرض بيانات الكتب الحقيقية فقط، وهي غير متاحة الآن. حاول لاحقًا.")),
    "demo": (N_("البيانات التجريبية غير متاحة"), N_("الموقع مضبوط على الوضع التجريبي، والبيانات التجريبية غير متاحة الآن.")),
}


def books_by_source(conn) -> dict:
    return {r["source"]: r["n"] for r in conn.execute("SELECT source, COUNT(*) n FROM books GROUP BY source")}


def problem(conn, mode: str) -> str | None:
    """None when the database matches the configured mode, otherwise a short machine-readable reason (for logs and the
    admin page, never for ordinary visitors). 'auto' accepts what the database holds but still refuses a mixed database."""
    by_source = books_by_source(conn)
    if not sum(by_source.values()):
        return "no_books"
    kind = db.get_setting(conn, "data_source_kind")
    if by_source.get("sample") and (by_source.get("dataset") or kind == "dataset"):
        return "mixed_sample_and_real_books"
    if mode == "auto":
        return None
    if kind != EXPECTED_KIND[mode]:
        return f"database_kind_is_{kind or 'unknown'}"
    if mode == "real" and by_source.get("sample"):
        return "sample_books_in_real_database"
    if mode == "demo" and by_source.get("dataset"):
        return "real_books_in_demo_database"
    return None


def diagnostics(conn, config: dict, model_meta: dict | None) -> dict:
    """For the admin page only: file NAMES (never full paths), counts and whether model and database agree."""
    mode = config.get("DATA_MODE", "auto")
    meta = model_meta or {}
    kind = db.get_setting(conn, "data_source_kind")
    model_ok = None
    if model_meta is not None:
        model_ok = (meta.get("data_source_kind") == kind and meta.get("data_source") == db.get_setting(conn, "data_source_label")
                    and meta.get("db_id") in (None, db.get_db_id(conn)))
    return {
        "mode": mode, "problem": problem(conn, mode), "kind": kind,
        "label": db.get_setting(conn, "data_source_label"), "books_by_source": books_by_source(conn),
        "database_file": Path(str(config.get("DATABASE"))).name, "artifact_folder": Path(str(config.get("ARTIFACT_DIR"))).name,
        "model_source": meta.get("data_source"), "model_matches_database": model_ok,
        "dataset_ratings": conn.execute("SELECT COUNT(*) FROM dataset_ratings").fetchone()[0],
        "isbn10": conn.execute("SELECT COUNT(*) FROM books WHERE isbn != ''").fetchone()[0],
    }
