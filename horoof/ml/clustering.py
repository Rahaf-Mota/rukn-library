"""K-means over item vectors with cosine distance (the clustering step of the cited paper).

The paper clusters books, then recommends books that sit in the same cluster as a
book the user rated. Clustering L2-normalised vectors with Euclidean K-means is
equivalent to clustering by cosine distance, because for unit vectors
||a - b||^2 = 2 * (1 - cos(a, b)).
"""
from __future__ import annotations

from typing import Iterable, Sequence

import numpy as np
from sklearn.cluster import KMeans
from sklearn.preprocessing import normalize


class ClusterModel:
    def __init__(self, book_ids: Sequence[int], labels: np.ndarray, vectors: np.ndarray):
        self.book_ids = np.asarray(book_ids, dtype=int)
        self.labels = np.asarray(labels, dtype=int)
        self.vectors = vectors                      # L2-normalised rows
        self.row_of = {int(b): i for i, b in enumerate(self.book_ids)}

    @classmethod
    def fit(cls, vectors: np.ndarray, book_ids: Sequence[int], k: int | None = None, seed: int = 0) -> "ClusterModel":
        vectors = normalize(np.asarray(vectors, dtype=float))
        n = len(vectors)
        k = int(k or max(2, min(25, n // 6)))
        k = max(1, min(k, n))
        labels = KMeans(n_clusters=k, n_init=5, random_state=seed).fit_predict(vectors)
        return cls(book_ids, labels, vectors)

    def cluster_of(self, book_id: int) -> int | None:
        row = self.row_of.get(int(book_id))
        return None if row is None else int(self.labels[row])

    def candidate_rows(self, liked_ids: Iterable[int]) -> np.ndarray:
        """Row indices of every book sharing a cluster with at least one liked book."""
        clusters = {self.cluster_of(b) for b in liked_ids} - {None}
        if not clusters:
            return np.array([], dtype=int)
        return np.flatnonzero(np.isin(self.labels, list(clusters)))

    def recommend(self, liked_weights: dict[int, float], exclude: Iterable[int] = (), n: int = 10) -> list[int]:
        """Paper-style: candidates from the liked books' clusters, ranked by cosine to the liked profile."""
        rows = [self.row_of[int(b)] for b in liked_weights if int(b) in self.row_of]
        if not rows:
            return []
        weights = np.array([liked_weights[int(self.book_ids[r])] for r in rows], dtype=float)
        profile = normalize((weights[:, None] * self.vectors[rows]).sum(axis=0, keepdims=True))[0]
        candidates = self.candidate_rows(liked_weights)
        banned = {self.row_of[int(b)] for b in exclude if int(b) in self.row_of}
        scored = [(float(self.vectors[r] @ profile), r) for r in candidates if r not in banned]
        scored.sort(reverse=True)
        return [int(self.book_ids[r]) for _, r in scored[:n]]
