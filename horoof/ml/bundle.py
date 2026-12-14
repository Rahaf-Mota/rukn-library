"""Builds, saves and loads the recommendation artifacts ("model bundle") from the database."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.decomposition import TruncatedSVD
from sklearn.preprocessing import normalize

from .clustering import ClusterModel
from .collab import CollabModel
from .content import ContentModel, book_document
from .textutil import title_key

log = logging.getLogger(__name__)
BUNDLE_VERSION = 3
BUNDLE_FILE = "model_bundle.joblib"
MIN_RATINGS_TO_TRAIN_CF = 50


@dataclass
class ModelBundle:
    book_ids: np.ndarray
    titles: list
    authors: list
    languages: list
    levels: list
    genres: list                      # list[frozenset[str]] genre slugs per book
    tags: list                        # list[dict[str, int]] cleaned shelf tags per book
    goal_slugs: list
    goal_names: dict                  # slug -> Arabic display name
    goal_query_text: dict             # slug -> keywords text used as a TF-IDF query
    goal_scores: np.ndarray           # (n_books, n_goals) in [0, 1]
    goal_evidence: list               # list[dict[slug, list[str]]] per book
    avg_rating: np.ndarray
    ratings_count: np.ndarray
    popularity: np.ndarray            # Bayesian-average rating (1..5), never NaN
    dedup_keys: list
    content: ContentModel
    collab: CollabModel | None
    clusters: ClusterModel | None
    meta: dict = field(default_factory=dict)

    def __post_init__(self):
        self.index = {int(b): i for i, b in enumerate(self.book_ids)}

    def __len__(self) -> int:
        return len(self.book_ids)

    def variant(self, **changes) -> "ModelBundle":
        """Copy with some parts swapped (used by the evaluation to avoid train/test leakage)."""
        return replace(self, **changes)


def bayesian_average(avg: np.ndarray, count: np.ndarray) -> np.ndarray:
    """Shrinks each book's mean toward the global mean; books with few ratings stay near the global mean."""
    avg = np.asarray(avg, dtype=float)
    count = np.asarray(count, dtype=float)
    known = ~np.isnan(avg) & (count > 0)
    global_mean = float(np.average(avg[known], weights=count[known])) if known.any() else 3.5
    m = float(np.median(count[count > 0])) if (count > 0).any() else 1.0
    filled = np.where(np.isnan(avg), global_mean, avg)
    return (count / (count + m)) * filled + (m / (count + m)) * global_mean


def popularity_from_ratings(book_ids: np.ndarray, ratings: pd.DataFrame) -> np.ndarray:
    """Popularity prior computed ONLY from the given ratings (training split in the evaluation)."""
    stats = ratings.groupby("book_id")["rating"].agg(["mean", "count"])
    avg = stats["mean"].reindex(book_ids).to_numpy(dtype=float)
    count = stats["count"].reindex(book_ids).fillna(0).to_numpy(dtype=float)
    return bayesian_average(avg, count)


def books_signature(book_ids) -> str:
    return hashlib.md5(",".join(map(str, sorted(map(int, book_ids)))).encode()).hexdigest()[:12]


def load_training_ratings(conn: sqlite3.Connection, min_rating: int = 0) -> pd.DataFrame:
    """Dataset ratings plus Horoof users' ratings (their ids are negated so the two never collide)."""
    dataset = pd.read_sql_query("SELECT dataset_user_id AS user_id, book_id, rating FROM dataset_ratings", conn)
    users = pd.read_sql_query("SELECT -user_id AS user_id, book_id, rating FROM ratings", conn)
    frame = pd.concat([dataset, users], ignore_index=True)
    if min_rating and min_rating > 1:
        frame = frame[frame["rating"] >= min_rating]
    return frame


def build_bundle(conn: sqlite3.Connection, config: dict, train_collab: bool = True) -> ModelBundle:
    """Build every artifact from the database. `train_collab=False` skips the SVD (the evaluation
    trains its own on the training split only, to avoid leakage)."""
    books = pd.read_sql_query(
        "SELECT id, title, authors, description, language_code, average_rating, ratings_count, reading_level "
        "FROM books ORDER BY id", conn)
    if books.empty:
        raise ValueError("The database has no books. Run `python manage.py ingest` first.")
    book_ids = books["id"].to_numpy(dtype=int)
    index = {int(b): i for i, b in enumerate(book_ids)}

    tags: list[dict] = [dict() for _ in book_ids]
    for r in conn.execute("SELECT book_id, tag, count FROM book_tags"):
        if r["book_id"] in index:
            tags[index[r["book_id"]]][r["tag"]] = r["count"]
    genres: list[set] = [set() for _ in book_ids]
    for r in conn.execute("SELECT bg.book_id, g.slug FROM book_genres bg JOIN genres g ON g.id = bg.genre_id"):
        if r["book_id"] in index:
            genres[index[r["book_id"]]].add(r["slug"])

    goal_rows = conn.execute("SELECT id, slug, name_ar, keywords, tag_hints FROM reading_goals ORDER BY id").fetchall()
    goal_slugs = [g["slug"] for g in goal_rows]
    goal_col = {g["id"]: j for j, g in enumerate(goal_rows)}
    goal_scores = np.zeros((len(book_ids), len(goal_rows)))
    goal_evidence: list[dict] = [dict() for _ in book_ids]
    for r in conn.execute("SELECT book_id, goal_id, score, evidence FROM book_goal_mappings"):
        if r["book_id"] in index and r["goal_id"] in goal_col:
            i, j = index[r["book_id"]], goal_col[r["goal_id"]]
            goal_scores[i, j] = r["score"]
            goal_evidence[i][goal_slugs[j]] = json.loads(r["evidence"] or "[]")
    goal_query_text = {}
    for g in goal_rows:
        words = json.loads(g["keywords"]) + [h.replace("-", " ") for h in json.loads(g["tag_hints"])]
        goal_query_text[g["slug"]] = " ".join(words)

    embeddings = _load_dataset_embeddings(conn, book_ids)
    documents = [
        book_document(b.title, b.authors, b.description, tags[i], genres[i])
        for i, b in enumerate(books.itertuples(index=False))
    ]
    content = ContentModel.fit(documents, book_ids, embeddings=embeddings)

    ratings = load_training_ratings(conn, config.get("MIN_RATING_THRESHOLD", 0)) if train_collab \
        else pd.DataFrame(columns=["user_id", "book_id", "rating"])
    collab = None
    if not train_collab:
        pass
    elif len(ratings) >= MIN_RATINGS_TO_TRAIN_CF:
        try:
            collab = CollabModel.fit(ratings, book_ids, k=20)
        except ValueError as exc:
            log.warning("collaborative model not trained: %s", exc)
    else:
        log.warning("only %d ratings: collaborative filtering disabled (content + goal + popularity only)",
                    len(ratings))

    clusters = _build_clusters(content, collab, book_ids)
    avg = books["average_rating"].to_numpy(dtype=float)
    count = books["ratings_count"].to_numpy(dtype=float)
    bundle = ModelBundle(
        book_ids=book_ids,
        titles=books["title"].tolist(),
        authors=books["authors"].tolist(),
        languages=books["language_code"].tolist(),
        levels=books["reading_level"].tolist(),
        genres=[frozenset(g) for g in genres],
        tags=tags,
        goal_slugs=goal_slugs,
        goal_names={g["slug"]: g["name_ar"] for g in goal_rows},
        goal_query_text=goal_query_text,
        goal_scores=goal_scores,
        goal_evidence=goal_evidence,
        avg_rating=avg,
        ratings_count=count,
        popularity=bayesian_average(avg, count),
        dedup_keys=[title_key(t, a) for t, a in zip(books["title"], books["authors"])],
        content=content,
        collab=collab,
        clusters=clusters,
        meta={
            "version": BUNDLE_VERSION,
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "signature": books_signature(book_ids),
            "n_books": int(len(book_ids)),
            "n_training_ratings": int(len(ratings)),
            "collab_enabled": collab is not None,
            "svd_components": None if collab is None else int(collab.k),
            "n_clusters": None if clusters is None else int(clusters.labels.max() + 1),
            "data_source": _setting(conn, "data_source_label"),
            "data_source_kind": _setting(conn, "data_source_kind"),
            "db_id": _db_id(conn),
            "semantic_embeddings_enabled": content.embeddings is not None,
            "embedding_dim": None if content.embeddings is None else int(content.embeddings.shape[1]),
            "weights": config.get("HYBRID_WEIGHTS"),
        },
    )
    return bundle


def _load_dataset_embeddings(conn: sqlite3.Connection, book_ids: np.ndarray) -> np.ndarray | None:
    """Load embeddings.npy if available for the active dataset and align to book_ids."""
    candidates: list[Path] = []
    data_dir_row = conn.execute("SELECT value FROM app_settings WHERE key = 'data_source_dir'").fetchone()
    if data_dir_row and data_dir_row["value"]:
        candidates.append(Path(data_dir_row["value"]) / "embeddings.npy")
    label = _setting(conn, "data_source_label")
    if label:
        candidates.append(Path("data") / str(label) / "embeddings.npy")
    candidates.append(Path("data") / "khater" / "embeddings.npy")
    candidates.append(Path(r"data\khater\embeddings.npy"))

    emb_path = next((p for p in candidates if p.exists()), None)
    if emb_path is None:
        return None
    try:
        arr = np.load(emb_path)
    except Exception as exc:
        log.warning("could not load embeddings from %s: %s", emb_path, exc)
        return None
    if arr.ndim != 2 or arr.shape[1] == 0:
        return None
    if arr.shape[0] == len(book_ids):
        return arr.astype(np.float32)
    aligned = np.zeros((len(book_ids), arr.shape[1]), dtype=np.float32)
    matched = 0
    for idx, bid in enumerate(book_ids):
        b_int = int(bid)
        if 0 <= b_int < arr.shape[0]:
            aligned[idx] = arr[b_int]
            matched += 1
    return aligned if matched == len(book_ids) else None


def _db_id(conn: sqlite3.Connection) -> str:
    from ..db import get_db_id
    return get_db_id(conn)


def _setting(conn: sqlite3.Connection, key: str):
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _build_clusters(content: ContentModel, collab: CollabModel | None, book_ids) -> ClusterModel | None:
    n = len(book_ids)
    if n < 6:
        return None
    n_features = content.matrix.shape[1]
    parts = []
    comps = min(20, n - 1, n_features - 1)
    if comps >= 2:
        parts.append(normalize(TruncatedSVD(n_components=comps, random_state=0).fit_transform(content.matrix)))
    if collab is not None:
        parts.append(0.7 * normalize(collab.V))
    if not parts:
        return None
    return ClusterModel.fit(np.hstack(parts), book_ids)


def save_bundle(bundle: ModelBundle, directory: str | Path) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / BUNDLE_FILE
    joblib.dump(bundle, path, compress=3)
    (directory / "model_meta.json").write_text(json.dumps(bundle.meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_bundle(directory: str | Path) -> ModelBundle | None:
    """Load a saved bundle. Only ever load files this application wrote itself (joblib uses pickle)."""
    path = Path(directory) / BUNDLE_FILE
    if not path.exists():
        return None
    try:
        bundle = joblib.load(path)
    except Exception as exc:  # corrupted or written by an incompatible version
        log.warning("could not load %s: %s", path, exc)
        return None
    if getattr(bundle, "meta", {}).get("version") != BUNDLE_VERSION:
        return None
    return bundle
