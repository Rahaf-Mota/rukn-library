"""Collaborative filtering: baseline predictor + truncated-SVD on the residuals.

    prediction(u, i) = mu_u + b_i + <z_u, v_i>

* mu_u   user mean, shrunk toward the global mean (so a user with 1-2 ratings is not over-trusted)
* b_i    item bias, shrunk by ``damping_item`` (so a book with 2 ratings is not over-trusted)
* v_i    item factors: right singular vectors of the sparse residual matrix R[u, i] = r - mu_u - b_i
* z_u    "fold-in" user factors = R_u . V, computed from the user's own ratings only.

Fold-in means a brand-new user (a Horoof user who just rated 3 books) needs no model retraining.
Unrated cells are treated as 0 residual (the usual implicit assumption of SVD on sparse data).
"""
from __future__ import annotations

from typing import Mapping, Sequence

import numpy as np
import pandas as pd
from scipy import sparse
from sklearn.decomposition import TruncatedSVD


class CollabModel:
    def __init__(self, item_ids, V, item_bias, item_counts, global_mean, damping_user, damping_item):
        self.item_ids = np.asarray(item_ids, dtype=int)
        self.V = np.asarray(V, dtype=float)                 # (n_items, k)
        self.item_bias = np.asarray(item_bias, dtype=float)
        self.item_counts = np.asarray(item_counts, dtype=int)
        self.global_mean = float(global_mean)
        self.damping_user = float(damping_user)
        self.damping_item = float(damping_item)
        self.item_index = {int(b): i for i, b in enumerate(self.item_ids)}

    @property
    def k(self) -> int:
        return self.V.shape[1]

    # -- training -----------------------------------------------------------------------------
    @classmethod
    def fit(cls, ratings: pd.DataFrame, item_ids: Sequence[int], k: int = 20,
            damping_user: float = 2.0, damping_item: float = 10.0, seed: int = 0) -> "CollabModel":
        item_index = {int(b): i for i, b in enumerate(item_ids)}
        df = ratings[ratings["book_id"].isin(item_index)]
        if df.empty:
            raise ValueError("no ratings for known books")
        _, rows = np.unique(df["user_id"].to_numpy(), return_inverse=True)
        cols = df["book_id"].map(item_index).to_numpy()
        vals = df["rating"].to_numpy(dtype=float)
        n_users, n_items = rows.max() + 1, len(item_index)

        global_mean = vals.mean()
        user_sum = np.bincount(rows, weights=vals, minlength=n_users)
        user_cnt = np.bincount(rows, minlength=n_users)
        user_mean = (user_sum + damping_user * global_mean) / (user_cnt + damping_user)

        centered = vals - user_mean[rows]
        item_cnt = np.bincount(cols, minlength=n_items)
        item_bias = np.bincount(cols, weights=centered, minlength=n_items) / (item_cnt + damping_item)

        resid = centered - item_bias[cols]
        matrix = sparse.csr_matrix((resid, (rows, cols)), shape=(n_users, n_items))
        k_eff = int(max(1, min(k, n_items - 1, n_users - 1)))
        svd = TruncatedSVD(n_components=k_eff, n_iter=7, random_state=seed)
        svd.fit(matrix)
        return cls(item_ids, svd.components_.T, item_bias, item_cnt, global_mean, damping_user, damping_item)

    # -- prediction ---------------------------------------------------------------------------
    def predict(self, ratings: Mapping[int, float]) -> np.ndarray | None:
        """Predicted rating (1..5) for EVERY item from one user's own ratings. None if nothing usable."""
        idx = [self.item_index[int(b)] for b in ratings if int(b) in self.item_index]
        if not idx:
            return None
        vals = np.array([float(r) for b, r in ratings.items() if int(b) in self.item_index])
        mu = (vals.sum() + self.damping_user * self.global_mean) / (len(vals) + self.damping_user)
        resid = vals - mu - self.item_bias[idx]
        z = resid @ self.V[idx]
        return np.clip(mu + self.item_bias + self.V @ z, 1.0, 5.0)

    def predict_batch(self, ratings: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        """Vectorised fold-in for many users. Returns (user_ids, predictions[n_users, n_items])."""
        df = ratings[ratings["book_id"].isin(self.item_index)]
        users, rows = np.unique(df["user_id"].to_numpy(), return_inverse=True)
        cols = df["book_id"].map(self.item_index).to_numpy()
        vals = df["rating"].to_numpy(dtype=float)
        cnt = np.bincount(rows, minlength=len(users))
        mu = (np.bincount(rows, weights=vals, minlength=len(users)) + self.damping_user * self.global_mean) / (
            cnt + self.damping_user)
        resid = vals - mu[rows] - self.item_bias[cols]
        matrix = sparse.csr_matrix((resid, (rows, cols)), shape=(len(users), len(self.item_ids)))
        z = matrix @ self.V
        preds = mu[:, None] + self.item_bias[None, :] + z @ self.V.T
        return users, np.clip(preds, 1.0, 5.0)

    def reliable_mask(self, min_item_ratings: int) -> np.ndarray:
        """Items with enough training ratings for the CF score to be trusted."""
        return self.item_counts >= min_item_ratings

    def similar_items(self, book_id: int, n: int = 10) -> list[tuple[int, float]]:
        i = self.item_index.get(int(book_id))
        if i is None or not np.any(self.V[i]):
            return []
        norms = np.linalg.norm(self.V, axis=1)
        norms[norms == 0] = 1.0
        sims = (self.V @ self.V[i]) / (norms * norms[i])
        sims[i] = -1.0
        order = np.argsort(-sims)[:n]
        return [(int(self.item_ids[j]), float(sims[j])) for j in order]
