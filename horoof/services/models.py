"""Loads / rebuilds the recommendation bundle for the running web app (thread-safe, lazy)."""
from __future__ import annotations

import json
import logging
import threading

from .. import db
from ..ml.bundle import books_signature, build_bundle, load_bundle, save_bundle
from ..ml.hybrid import HybridRecommender

log = logging.getLogger(__name__)


class ModelUnavailable(RuntimeError):
    """Raised when there is no data to build a model from (e.g. nothing ingested yet)."""


class ModelManager:
    def __init__(self, config: dict):
        self.config = config
        self._lock = threading.Lock()
        self._bundle = None
        self._recommender = None

    def _current_signature(self, conn) -> str | None:
        ids = [r["id"] for r in conn.execute("SELECT id FROM books")]
        return books_signature(ids) if ids else None

    def get(self, conn):
        """Return (bundle, recommender), rebuilding first if the data changed (stale flag / new books)."""
        with self._lock:
            stale = db.get_setting(conn, "model_stale", "0") == "1"
            signature = self._current_signature(conn)
            if signature is None:
                raise ModelUnavailable("no books in the database")
            if self._bundle is None and not stale:
                self._bundle = load_bundle(self.config["ARTIFACT_DIR"])
            needs_build = (self._bundle is None or stale or self._bundle.meta.get("signature") != signature)
            if not needs_build and not self.belongs_to(conn, self._bundle):
                log.warning("model artifact in %s was built from a different database/data source; rebuilding",
                            self.config["ARTIFACT_DIR"])
                needs_build = True
            if needs_build:
                self._rebuild(conn)
            if self._recommender is None:
                self._recommender = self._make_recommender(self._bundle)
            return self._bundle, self._recommender

    @staticmethod
    def belongs_to(conn, bundle) -> bool:
        """An artifact is served only for the database (and data source) it was built from."""
        meta = bundle.meta
        if meta.get("data_source_kind") != db.get_setting(conn, "data_source_kind"):
            return False
        if meta.get("data_source") != db.get_setting(conn, "data_source_label"):
            return False
        owner = meta.get("db_id")          # artifacts built before db_id existed are accepted on kind+label+book ids
        return owner is None or owner == db.get_db_id(conn)

    def rebuild(self, conn):
        with self._lock:
            self._rebuild(conn)
            return self._bundle

    def _make_recommender(self, bundle):
        return HybridRecommender(
            bundle, self.config["HYBRID_WEIGHTS"],
            min_user_ratings=self.config["MIN_USER_RATINGS_CF"], min_item_ratings=self.config["MIN_ITEM_RATINGS_CF"],
            min_goal_relevance=self.config["MIN_GOAL_RELEVANCE"], like_threshold=self.config["LIKE_THRESHOLD"])

    def _rebuild(self, conn):
        log.info("rebuilding recommendation model")
        bundle = build_bundle(conn, self.config)
        save_bundle(bundle, self.config["ARTIFACT_DIR"])
        self._bundle = bundle
        self._recommender = self._make_recommender(bundle)
        n_user = conn.execute("SELECT COUNT(*) c FROM ratings").fetchone()["c"]
        conn.execute(
            "INSERT INTO model_runs(data_source, n_books, n_dataset_ratings, n_user_ratings, config_json) "
            "VALUES (?,?,?,?,?)",
            (str(bundle.meta.get("data_source")), len(bundle),
             bundle.meta["n_training_ratings"] - n_user, n_user, json.dumps(bundle.meta, default=str)))
        db.set_setting(conn, "model_stale", "0")
        db.set_setting(conn, "user_ratings_pending", "0")

    def info(self):
        return None if self._bundle is None else dict(self._bundle.meta)
