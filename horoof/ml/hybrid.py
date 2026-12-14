"""Hybrid ranking: goal relevance + content similarity + collaborative filtering + preferences.

For every candidate book we compute up to five components, min-max normalise each one over
the candidate set, and take a weighted average over the components that are AVAILABLE for
that book (weights are re-normalised, so a missing signal is never counted as a zero):

    score(b) = sum_c w_c * x_c(b) * avail_c(b)  /  sum_c w_c * avail_c(b)

Components
  goal        0.7 * keyword-mapping score + 0.3 * TF-IDF similarity to the goal's keywords
  content     cosine similarity to a profile of the books the user liked/favourited
  collab      SVD predicted rating (only for users with enough ratings, only for books with enough ratings)
  preference  selected genres (0.7) and reading-level match (0.3)
  popularity  Bayesian-average rating; always available, so it is also the cold-start fallback

Weights are configurable design defaults, not tuned optima (see docs/ALGORITHMS.md).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from ..config import DEFAULT_WEIGHTS
from ..i18n import t
from .explain import build_reasons, level_gap

COMPONENTS = ("goal", "content", "collab", "preference", "popularity")


@dataclass
class UserContext:
    goals: list = field(default_factory=list)
    genres: list = field(default_factory=list)
    level: str | None = None
    ratings: dict = field(default_factory=dict)      # {book_id: 1..5} the user's own explicit ratings
    favorites: set = field(default_factory=set)
    read_ids: set = field(default_factory=set)       # marked as read (excluded from results)
    exclude_ids: set = field(default_factory=set)


@dataclass
class Recommendation:
    book_id: int
    score: float
    components: dict
    reasons: list
    anchor_book_id: int | None = None


@dataclass
class RecommendationResult:
    items: list
    notes: list = field(default_factory=list)        # machine-readable fallback codes
    used: dict = field(default_factory=dict)         # which components had data for this user


def _minmax(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Scale to [0, 1] over `mask`; NaN stays NaN; a constant signal becomes a neutral 0.5."""
    out = np.full(values.shape, np.nan)
    sel = mask & ~np.isnan(values)
    if not sel.any():
        return out
    lo, hi = values[sel].min(), values[sel].max()
    out[sel] = 0.5 if hi - lo < 1e-12 else (values[sel] - lo) / (hi - lo)
    return out


class HybridRecommender:
    def __init__(self, bundle, weights: dict | None = None, min_user_ratings: int = 3,
                 min_item_ratings: int = 5, min_goal_relevance: float = 0.15, like_threshold: int = 4):
        self.bundle = bundle
        self.weights = {**DEFAULT_WEIGHTS, **(weights or {})}
        self.min_user_ratings = min_user_ratings
        self.min_item_ratings = min_item_ratings
        self.min_goal_relevance = min_goal_relevance
        self.like_threshold = like_threshold

    # -- user profile -------------------------------------------------------------------------
    def liked_weights(self, ctx: UserContext) -> dict[int, float]:
        """Books that define the user's taste: ratings >= threshold (weight 0.5 for 4, 1.0 for 5) and favourites."""
        weights: dict[int, float] = {}
        for book_id, rating in ctx.ratings.items():
            if rating >= self.like_threshold:
                weights[int(book_id)] = (rating - 3) / 2.0
        for book_id in ctx.favorites:
            weights[int(book_id)] = max(weights.get(int(book_id), 0.0), 1.0)
        return {b: w for b, w in weights.items() if b in self.bundle.index}

    # -- main entry ---------------------------------------------------------------------------
    def recommend(self, ctx: UserContext, n: int = 12, filters: dict | None = None) -> RecommendationResult:
        b = self.bundle
        filters = filters or {}
        N = len(b)
        notes: list[str] = []

        excluded = np.zeros(N, dtype=bool)
        for book_id in set(ctx.read_ids) | set(ctx.exclude_ids) | set(ctx.ratings):
            if int(book_id) in b.index:
                excluded[b.index[int(book_id)]] = True
        candidates = ~excluded
        if filters.get("genre"):
            candidates &= np.array([filters["genre"] in g for g in b.genres])
        if filters.get("level"):
            candidates &= np.array([lv == filters["level"] for lv in b.levels])
        if filters.get("min_rating"):
            known = ~np.isnan(b.avg_rating)
            candidates &= known & (b.avg_rating >= float(filters["min_rating"]))
        if not candidates.any():
            return RecommendationResult([], ["no_candidates"], {})

        goals = [g for g in ctx.goals if g in b.goal_slugs]
        raw = {name: np.full(N, np.nan) for name in COMPONENTS}
        goal_mapping = None

        # goal -----------------------------------------------------------------------------
        if goals:
            cols = [b.goal_slugs.index(g) for g in goals]
            sub = b.goal_scores[:, cols]
            goal_mapping = 0.7 * sub.max(axis=1) + 0.3 * sub.mean(axis=1)
            query = b.content.query_scores(" ".join(b.goal_query_text[g] for g in goals))
            top = query.max()
            query = query / top if top > 0 else query
            raw["goal"] = 0.7 * goal_mapping + 0.3 * query
        elif ctx.goals:
            notes.append("unknown_goal_ignored")

        # content ----------------------------------------------------------------------------
        liked = self.liked_weights(ctx)
        profile = b.content.profile(liked) if liked else None
        if profile is not None:
            raw["content"] = b.content.cosine_to(profile)
        else:
            notes.append("no_history")

        # collaborative ----------------------------------------------------------------------
        if b.collab is None:
            notes.append("collab_unavailable_no_model")
        elif len(ctx.ratings) < self.min_user_ratings:
            notes.append("collab_unavailable_cold_user")
        else:
            predicted = b.collab.predict(ctx.ratings)
            if predicted is None:
                notes.append("collab_unavailable_cold_user")
            else:
                reliable = b.collab.reliable_mask(self.min_item_ratings)
                if not reliable.all():
                    notes.append("collab_skipped_for_cold_books")
                raw["collab"] = np.where(reliable, (predicted - 1.0) / 4.0, np.nan)

        # preference -------------------------------------------------------------------------
        if ctx.genres:
            raw["preference"] = np.array([1.0 if set(ctx.genres) & g else 0.0 for g in b.genres])

        raw["popularity"] = b.popularity.astype(float)

        # goal gate: hard-filter weakly related books, relax when too few remain -----------
        if goals:
            keep = candidates & (goal_mapping >= self.min_goal_relevance)
            if keep.sum() < n:
                notes.append("goal_relaxed")
                masked = np.where(candidates, raw["goal"], -np.inf)
                pool = np.argsort(-masked)[: max(4 * n, int(keep.sum()))]
                keep = np.zeros(N, dtype=bool)
                keep[pool] = True
                keep &= candidates
            candidates = keep

        # normalise + combine ----------------------------------------------------------------
        norm = {name: _minmax(raw[name], candidates) for name in COMPONENTS}
        weight_vec = np.array([self.weights.get(name, 0.0) for name in COMPONENTS], dtype=float)
        stack = np.vstack([norm[name] for name in COMPONENTS])            # (5, N)
        avail = ~np.isnan(stack)
        numerator = (np.nan_to_num(stack) * weight_vec[:, None] * avail).sum(axis=0)
        denominator = (weight_vec[:, None] * avail).sum(axis=0)
        score = np.where(denominator > 0, numerator / np.maximum(denominator, 1e-12), 0.0)
        score = np.where(candidates, score, -np.inf)

        used = {name: bool((~np.isnan(norm[name]) & candidates).any()) for name in COMPONENTS}
        personal = used["goal"] or used["content"] or used["collab"] or used["preference"]

        # rank, drop duplicate editions, explain -------------------------------------------
        items: list[Recommendation] = []
        seen_keys: set[str] = set()
        for i in np.argsort(-score, kind="stable"):
            if not np.isfinite(score[i]) or len(items) >= n:
                break
            key = b.dedup_keys[i]
            if key in seen_keys:
                continue
            seen_keys.add(key)
            comps = {name: float(norm[name][i]) for name in COMPONENTS}
            reasons, anchor = build_reasons(b, ctx, int(i), comps, liked, used_fallback_only=not personal)
            items.append(Recommendation(
                book_id=int(b.book_ids[i]), score=float(score[i]),
                components={k: (None if np.isnan(v) else round(v, 4)) for k, v in comps.items()},
                reasons=reasons, anchor_book_id=anchor))
        return RecommendationResult(items, notes, used)

    # -- related books (book-details page) ----------------------------------------------------
    def related(self, book_id: int, n: int = 6, exclude=()) -> list[dict]:
        """Books similar to one book: TF-IDF similarity + same-cluster bonus + CF item similarity."""
        b = self.bundle
        i = b.index.get(int(book_id))
        if i is None:
            return []
        sims = b.content.cosine_to(b.content.matrix[i])
        score = 0.7 * sims
        same_cluster = np.zeros(len(b), dtype=bool)
        if b.clusters is not None:
            same_cluster = b.clusters.labels == b.clusters.labels[b.clusters.row_of[int(book_id)]]
            score = score + 0.15 * same_cluster
        cf_sim = np.zeros(len(b))
        if b.collab is not None and np.any(b.collab.V[b.collab.item_index[int(book_id)]]):
            vi = b.collab.V[b.collab.item_index[int(book_id)]]
            norms = np.linalg.norm(b.collab.V, axis=1)
            norms[norms == 0] = 1.0
            cf_sim = np.clip((b.collab.V @ vi) / (norms * np.linalg.norm(vi)), 0, 1)
            cf_sim[b.collab.item_counts < self.min_item_ratings] = 0.0
            score = score + 0.15 * cf_sim
        score[i] = -np.inf
        for other in exclude:
            if int(other) in b.index:
                score[b.index[int(other)]] = -np.inf

        out, seen = [], {b.dedup_keys[i]}
        for j in np.argsort(-score, kind="stable"):
            if len(out) >= n or not np.isfinite(score[j]) or score[j] <= 0:
                break
            if b.dedup_keys[j] in seen:
                continue
            seen.add(b.dedup_keys[j])
            reasons = []
            shared = sorted(set(b.tags[i]) & set(b.tags[j]), key=lambda t: -b.tags[j][t])[:3]
            if sims[j] >= 0.1 and shared:
                reasons.append(t("وسوم مشتركة: {tags}.", tags=t("، ").join(tag.replace("-", " ") for tag in shared)))
            elif sims[j] >= 0.1:
                reasons.append(t("موضوعه ووصفه قريبان من هذا الكتاب."))
            if same_cluster[j]:
                reasons.append(t("من نفس مجموعة الكتب المتقاربة (K-means)."))
            if cf_sim[j] >= 0.5:
                reasons.append(t("قرّاء هذا الكتاب قيّموا الكتاب الآخر بنمط مشابه."))
            if not reasons:
                reasons.append(t("تشابه عام في الموضوع."))
            out.append({"book_id": int(b.book_ids[j]), "score": float(score[j]), "reasons": reasons})
        return out
