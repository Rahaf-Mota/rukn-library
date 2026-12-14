"""Reproducible offline evaluation without train/test leakage.

Protocol
  1. Use the imported dataset ratings only (never Horoof users' live ratings).
  2. For every user with >= min_user_ratings ratings, hold out a random `test_frac` of THEIR ratings
     (seeded). Everything that learns from ratings -- the SVD model, the popularity prior, the
     K-means item clusters, the user profiles -- is fitted/computed on the training part only.
     (books.average_rating is never used here because it already contains the test ratings.)
  3. A held-out rating >= like_threshold is a "relevant" item for ranking metrics.
  4. Every method ranks all books the user has not rated in training; the top-K are scored.

Methods compared
  random / most_rated   uniform random order / number of TRAIN ratings per book (simple baselines)
  popularity      Bayesian-average rating from training ratings (non-personalised baseline)
  content         TF-IDF profile of the user's liked training books
  collab          SVD fold-in predicted rating
  cluster_paper   paper-style: K-means clusters of rating-based item vectors + cosine in the cluster
  hybrid          HybridRecommender with content + collab + popularity (no goal: offline data has no goals)

Two kinds of metrics are reported separately, because they answer different questions:
  * ranking metrics (Precision/Recall/MAP/NDCG@K, coverage, diversity): "are the top-K lists good?"
  * rating-prediction metrics (RMSE/MAE) and like-classification (sensitivity/specificity/F1/AUC,
    the metrics of the cited paper): "how well is an individual rating predicted?"
The goal-based component cannot be evaluated offline (no dataset has reading goals); see docs/EVALUATION.md.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score
from sklearn.preprocessing import normalize

from .bundle import build_bundle, popularity_from_ratings
from .clustering import ClusterModel
from .collab import CollabModel
from .hybrid import HybridRecommender, UserContext

log = logging.getLogger(__name__)
METHODS = ("random", "most_rated", "popularity", "content", "collab", "cluster_paper", "hybrid")


def split_ratings(ratings: pd.DataFrame, test_frac: float, min_user_ratings: int, seed: int):
    """Per-user random hold-out. Returns (train, test)."""
    counts = ratings.groupby("user_id")["rating"].transform("size")
    df = ratings[counts >= min_user_ratings].copy()
    rng = np.random.default_rng(seed)
    df["_r"] = rng.random(len(df))
    df["_rank"] = df.groupby("user_id")["_r"].rank(method="first")
    n_user = df.groupby("user_id")["rating"].transform("size")
    n_test = np.maximum(1, np.round(n_user * test_frac)).astype(int)
    is_test = df["_rank"] > (n_user - n_test)
    cols = ["user_id", "book_id", "rating"]
    return df.loc[~is_test, cols].reset_index(drop=True), df.loc[is_test, cols].reset_index(drop=True)


def _top_k(scores: np.ndarray, banned: list[int], k: int) -> list[int]:
    s = scores.astype(float).copy()
    s[banned] = -np.inf
    k = min(k, int(np.isfinite(s).sum()))
    if k <= 0:
        return []
    part = np.argpartition(-s, k - 1)[:k]
    return [int(i) for i in part[np.argsort(-s[part], kind="stable")]]


def ranking_metrics(rec_lists: dict, relevant: dict, ks, n_books: int, content_matrix) -> dict:
    out = {}
    for k in ks:
        prec, rec, ndcg, ap, hit, div = [], [], [], [], [], []
        shown: set[int] = set()
        for user, items in rec_lists.items():
            rel = relevant[user]
            top = items[:k]
            shown.update(top)
            flags = np.array([1.0 if i in rel else 0.0 for i in top])
            hits = flags.sum()
            prec.append(hits / k)
            rec.append(hits / len(rel))
            hit.append(1.0 if hits > 0 else 0.0)
            discounts = 1.0 / np.log2(np.arange(2, len(top) + 2))
            idcg = (1.0 / np.log2(np.arange(2, min(len(rel), k) + 2))).sum()
            ndcg.append(float((flags * discounts).sum() / idcg) if idcg > 0 else 0.0)
            cum = np.cumsum(flags) / np.arange(1, len(top) + 1)
            ap.append(float((cum * flags).sum() / min(len(rel), k)))
            if len(top) > 1:
                sub = content_matrix[top]
                sim = np.asarray((sub @ sub.T).todense())
                div.append(float(1.0 - (sim.sum() - np.trace(sim)) / (len(top) * (len(top) - 1))))
        out[f"K={k}"] = {
            "precision": float(np.mean(prec)), "recall": float(np.mean(rec)), "ndcg": float(np.mean(ndcg)),
            "map": float(np.mean(ap)), "hit_rate": float(np.mean(hit)),
            "coverage": len(shown) / n_books, "diversity": float(np.mean(div)) if div else None,
        }
    return out


def _like_metrics(y_true: np.ndarray, y_pred: np.ndarray, y_score: np.ndarray) -> dict:
    tp = int(((y_true == 1) & (y_pred == 1)).sum()); tn = int(((y_true == 0) & (y_pred == 0)).sum())
    fp = int(((y_true == 0) & (y_pred == 1)).sum()); fn = int(((y_true == 1) & (y_pred == 0)).sum())
    sens = tp / (tp + fn) if tp + fn else None
    spec = tn / (tn + fp) if tn + fp else None
    prec = tp / (tp + fp) if tp + fp else None
    f1 = 2 * prec * sens / (prec + sens) if prec and sens else 0.0 if prec is not None and sens is not None else None
    auc = float(roc_auc_score(y_true, y_score)) if 0 < y_true.sum() < len(y_true) else None
    return {"sensitivity": sens, "specificity": spec, "f1": f1, "auc": auc, "tp": tp, "tn": tn, "fp": fp, "fn": fn}


def run_evaluation(conn: sqlite3.Connection, config: dict, ks=(5, 10), test_frac: float = 0.2,
                   min_user_ratings: int = 5, max_eval_users: int = 2000, seed: int = 42, svd_k: int = 20) -> dict:
    started = time.time()
    like = int(config.get("LIKE_THRESHOLD", 4))
    ratings = pd.read_sql_query("SELECT dataset_user_id AS user_id, book_id, rating FROM dataset_ratings", conn)
    if ratings.empty:
        raise ValueError("No dataset ratings in the database: run `python manage.py ingest` first.")
    train, test = split_ratings(ratings, test_frac, min_user_ratings, seed)
    if train.empty or test.empty:
        raise ValueError(f"Not enough users with >= {min_user_ratings} ratings to evaluate.")

    bundle = build_bundle(conn, config, train_collab=False)
    n_books = len(bundle)
    collab = CollabModel.fit(train, bundle.book_ids, k=svd_k, seed=seed)
    popularity = popularity_from_ratings(bundle.book_ids, train)
    # simple baselines: number of TRAIN ratings per book (most-rated) and uniform random
    most_rated = train.groupby("book_id").size().reindex(bundle.book_ids).fillna(0).to_numpy(dtype=float)
    clusters = ClusterModel.fit(normalize(collab.V), bundle.book_ids, seed=seed)
    eval_bundle = bundle.variant(collab=collab, popularity=popularity, clusters=None)
    hybrid = HybridRecommender(
        eval_bundle, config.get("HYBRID_WEIGHTS"), min_user_ratings=config.get("MIN_USER_RATINGS_CF", 3),
        min_item_ratings=config.get("MIN_ITEM_RATINGS_CF", 5), like_threshold=like)
    idx = bundle.index

    relevant_all = {u: {idx[b] for b in g["book_id"]} for u, g in test[test["rating"] >= like].groupby("user_id")}
    users = sorted(relevant_all)
    rng = np.random.default_rng(seed)
    if len(users) > max_eval_users:
        users = sorted(rng.choice(users, size=max_eval_users, replace=False).tolist())
    relevant = {u: relevant_all[u] for u in users}
    train_by_user = {u: g for u, g in train.groupby("user_id")}
    kmax = max(ks)

    # CF predictions for all evaluated users in one vectorised pass
    cf_users, cf_preds = collab.predict_batch(train[train["user_id"].isin(users)])
    cf_row = {int(u): i for i, u in enumerate(cf_users)}

    lists = {m: {} for m in METHODS}
    fallback = {"content_no_liked_books": 0, "cluster_padded_with_popularity": 0}
    for u in users:
        g = train_by_user[u]
        banned = [idx[b] for b in g["book_id"]]
        user_ratings = dict(zip(g["book_id"].astype(int), g["rating"].astype(int)))
        lists["popularity"][u] = _top_k(popularity, banned, kmax)
        lists["most_rated"][u] = _top_k(most_rated, banned, kmax)
        # a fresh random order per user (seeded) so the baseline is not one fixed list
        lists["random"][u] = _top_k(np.random.default_rng([seed, int(u)]).random(n_books), banned, kmax)
        lists["collab"][u] = _top_k(cf_preds[cf_row[u]], banned, kmax)
        ctx = UserContext(ratings=user_ratings)
        profile = bundle.content.profile(hybrid.liked_weights(ctx))
        if profile is None:
            fallback["content_no_liked_books"] += 1
            lists["content"][u] = lists["popularity"][u]
        else:
            lists["content"][u] = _top_k(bundle.content.cosine_to(profile), banned, kmax)
        liked = hybrid.liked_weights(ctx)
        picked = [idx[b] for b in clusters.recommend(liked, exclude=g["book_id"], n=kmax)]
        if len(picked) < kmax:
            fallback["cluster_padded_with_popularity"] += 1
            extra = [i for i in lists["popularity"][u] if i not in set(picked)]
            picked = (picked + extra)[:kmax]
        lists["cluster_paper"][u] = picked
        lists["hybrid"][u] = [idx[x.book_id] for x in hybrid.recommend(ctx, n=kmax).items]

    ranking = {m: ranking_metrics(lists[m], relevant, ks, n_books, bundle.content.matrix) for m in METHODS}
    ranking = {f"K={k}": {m: ranking[m][f"K={k}"] for m in METHODS} for k in ks}

    # ---- rating prediction + like classification on the held-out ratings -------------------------
    test_u = test[test["user_id"].isin(cf_row)].copy()
    global_mean = float(train["rating"].mean())
    user_mean = train.groupby("user_id")["rating"].mean()
    item_stats = train.groupby("book_id")["rating"].agg(["sum", "count"])
    item_mean = ((item_stats["sum"] + 10 * global_mean) / (item_stats["count"] + 10)).reindex(bundle.book_ids)
    item_mean = item_mean.fillna(global_mean)
    t_items = test_u["book_id"].map(idx).to_numpy()
    t_rows = test_u["user_id"].map(cf_row).to_numpy()
    y = test_u["rating"].to_numpy(dtype=float)
    preds = {
        "global_mean": np.full(len(y), global_mean),
        "user_mean": test_u["user_id"].map(user_mean).to_numpy(dtype=float),
        "item_mean": item_mean.to_numpy()[t_items],
        "collab": cf_preds[t_rows, t_items],
    }
    rating_pred = {m: {"rmse": float(np.sqrt(np.mean((p - y) ** 2))), "mae": float(np.mean(np.abs(p - y)))}
                   for m, p in preds.items()}
    # paper-style "like" classification; rule without tuning: positive if prediction >= user's own mean
    y_like = (y >= like).astype(int)
    u_mean = preds["user_mean"]
    like_cls = {}
    for m in ("item_mean", "collab"):
        like_cls[m] = _like_metrics(y_like, (preds[m] >= u_mean).astype(int), preds[m])

    sample = bundle.meta.get("data_source_kind") == "sample"
    results = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "data_source": bundle.meta.get("data_source"),
        "data_source_kind": bundle.meta.get("data_source_kind"),
        "warning": ("SYNTHETIC SAMPLE DATA: these numbers only show that the pipeline runs end-to-end. "
                    "They are not evidence of real-world recommendation quality.") if sample else None,
        "config": {"ks": list(ks), "test_frac": test_frac, "min_user_ratings": min_user_ratings,
                   "max_eval_users": max_eval_users, "seed": seed, "svd_components": collab.k,
                   "like_threshold": like, "weights": hybrid.weights,
                   "min_rating_threshold": config.get("MIN_RATING_THRESHOLD", 0)},
        "split": {"users_with_enough_ratings": int(train["user_id"].nunique()),
                  "users_evaluated_ranking": len(users), "train_ratings": int(len(train)),
                  "test_ratings": int(len(test)), "books": n_books},
        "ranking": ranking,
        "rating_prediction": rating_pred,
        "like_classification": like_cls,
        "fallbacks": fallback,
        "notes": [
            "Goal-based relevance is not evaluated offline: no dataset contains reading goals.",
            "cluster_paper follows the cited paper's idea (K-means + cosine); its numbers are comparable "
            "only as a baseline, not as a reproduction of the paper's reported results.",
            "Like-classification rule: predicted positive when the predicted rating >= the user's training mean.",
        ],
        "seconds": round(time.time() - started, 1),
    }
    return results


def save_evaluation(conn: sqlite3.Connection, results: dict, artifact_dir: str | Path) -> Path:
    artifact_dir = Path(artifact_dir)
    artifact_dir.mkdir(parents=True, exist_ok=True)
    path = artifact_dir / "evaluation.json"
    path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    conn.execute(
        "INSERT INTO evaluation_runs(data_source, config_json, results_json) VALUES (?,?,?)",
        (str(results.get("data_source")), json.dumps(results["config"]), json.dumps(results, ensure_ascii=False)))
    conn.commit()
    return path
