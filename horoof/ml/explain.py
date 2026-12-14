"""Human-readable (Arabic) explanations built ONLY from signals that actually fired.

Every sentence below is guarded by the same condition that gave the signal weight in
`hybrid.py`, so an explanation can never claim something the scoring did not use.
"""
from __future__ import annotations

import numpy as np

from ..i18n import get_language, localized, t
from .genres import GENRE_BY_SLUG, LEVEL_INDEX, READING_LEVELS
from .goals import GOAL_BY_SLUG

LEVEL_NAMES = {slug: (ar, en) for slug, ar, en in READING_LEVELS}


def _level_name(slug) -> str:
    ar, en = LEVEL_NAMES.get(slug, (slug, slug))
    return localized(ar, en)


def _goal_name(bundle, slug) -> str:
    """Display name of a goal in the page language (the bundle stores the Arabic one)."""
    if get_language() == "en" and slug in GOAL_BY_SLUG:
        return GOAL_BY_SLUG[slug].name_en
    return bundle.goal_names.get(slug, slug)


def _tags_text(tags: list[str]) -> str:
    return t("، ").join(tag.replace("-", " ") for tag in tags[:3])


def find_anchor(bundle, i: int, liked_weights: dict[int, float], min_similarity: float = 0.08):
    """The liked book most similar to book `i` (row index), with its similarity, or (None, 0)."""
    rows = [bundle.index[b] for b in liked_weights if b in bundle.index and bundle.index[b] != i]
    if not rows:
        return None, 0.0
    sims = np.asarray((bundle.content.matrix[rows] @ bundle.content.matrix[i].T).todense()).ravel()
    j = int(np.argmax(sims))
    return (rows[j], float(sims[j])) if sims[j] >= min_similarity else (None, float(sims[j]))


def build_reasons(bundle, ctx, i: int, components: dict, liked_weights: dict[int, float],
                  used_fallback_only: bool) -> tuple[list[str], int | None]:
    """Returns (reasons, anchor_book_id). `components` holds the NORMALISED scores (NaN = not used)."""
    reasons: list[str] = []
    anchor_id: int | None = None

    # 1. goal relevance (uses the stored evidence behind the goal mapping)
    if ctx.goals:
        picks = [(bundle.goal_scores[i, bundle.goal_slugs.index(g)], g) for g in ctx.goals if g in bundle.goal_slugs]
        if picks:
            score, slug = max(picks)
            if score >= 0.25:
                evidence = bundle.goal_evidence[i].get(slug, [])
                shown = [e for e in evidence if e in bundle.tags[i]]
                name = _goal_name(bundle, slug)
                if shown:
                    reasons.append(t("يناسب هدفك «{name}»: وسوم الكتاب تشمل {tags}.", name=name, tags=_tags_text(shown)))
                else:
                    reasons.append(t("يناسب هدفك «{name}»: عنوانه ووصفه يتضمنان كلمات مرتبطة بهذا الهدف.", name=name))

    # 2. similarity to books the user liked
    content = components.get("content", np.nan)
    if not np.isnan(content) and content >= 0.5:
        row, _sim = find_anchor(bundle, i, liked_weights)
        if row is not None:
            anchor_id = int(bundle.book_ids[row])
            reasons.append(t("يشبه كتبًا أعجبتك في الموضوع والوسوم، مثل «{title}».", title=bundle.titles[row]))

    # 3. readers with similar taste
    collab = components.get("collab", np.nan)
    if not np.isnan(collab) and collab >= 0.6:
        reasons.append(t("قرّاء بذوق قريب من ذوقك قيّموه بدرجة عالية."))

    # 4. genre / level
    matched_genres = [g for g in ctx.genres if g in bundle.genres[i]]
    if matched_genres:
        names = t("، ").join(localized(GENRE_BY_SLUG[g][1], GENRE_BY_SLUG[g][2]) for g in matched_genres[:2] if g in GENRE_BY_SLUG)
        if names:
            reasons.append(t("ضمن نوعك المفضّل: {names}.", names=names))


    # 5. honest fallback when nothing personal fired
    if not reasons:
        if used_fallback_only:
            reasons.append(t("ترشيح عام بتقييم مرتفع، لأنه لا توجد معلومات كافية بعد لتخصيص أدق."))
        else:
            reasons.append(t("يظهر هنا لأن مجموع إشارات التوصية له مرتفع نسبيًا."))
    return reasons[:3], anchor_id


def level_gap(a: str | None, b: str | None) -> int:
    if a not in LEVEL_INDEX or b not in LEVEL_INDEX:
        return 0
    return abs(LEVEL_INDEX[a] - LEVEL_INDEX[b])
