"""Alternative covers: shown only when a book has no tier-A original.

They are AI-generated, abstract artwork made in advance for a small set of buckets (genre x mood, 3 variants each) -
never one picture per book, never built from a title, an author, a character or an existing cover, and with no lettering
inside the picture (the book's title/author are live text laid over it by the page).  They are never presented as the
original: the page always carries the AI label.  This module only SELECTS among files that exist; it generates nothing.

A file is used only if it is listed in `provenance.json` next to the images (model + created date), so a picture whose
origin is unknown can never receive the label.
"""
from __future__ import annotations

import json
from pathlib import Path

from ..ml.genres import GENRES
from ..ml.goals import GOALS

VARIANTS = 3
GENERIC_GENRES = frozenset({"fiction", "classics"})
MIN_GOAL_SCORE = 0.15                       # same threshold the recommender uses for "this goal applies"
GENERAL = "general"
DESIGN_FILE = Path(__file__).resolve().parent.parent / "altcover_buckets.json"
_cache: dict[str, tuple] = {}


def pick_genre(slugs) -> str:
    """The most specific genre: first in the project's genre order, ignoring the generic ones unless they are all there is."""
    have = set(slugs or [])
    ordered = [g[0] for g in GENRES if g[0] in have]
    specific = [g for g in ordered if g not in GENERIC_GENRES]
    return (specific or ordered or [GENERAL])[0]


def pick_mood(goal_scores: dict) -> str:
    best, best_score = GENERAL, MIN_GOAL_SCORE
    for g in GOALS:
        s = goal_scores.get(g.slug)
        if s is not None and s >= best_score and (best == GENERAL or s > best_score):
            best, best_score = g.slug, s
    return best


def design() -> dict:
    try:
        st = DESIGN_FILE.stat()
        hit = _cache.get("design")
        if hit and hit[0] == st.st_mtime_ns:
            return hit[1]
        doc = json.loads(DESIGN_FILE.read_text(encoding="utf-8"))
        data = {"pairs": {tuple(p.split("|")) for p in doc["pairs"]}, "genres": set(doc["genres"]), "moods": set(doc["moods"])}
        _cache["design"] = (st.st_mtime_ns, data)
        return data
    except (OSError, ValueError, KeyError):
        return {"pairs": set(), "genres": set(), "moods": set()}


def chain(genre: str, mood: str) -> list[tuple[str, str]]:
    """Buckets to try, most specific first: genre+mood, genre only, mood only, fully general."""
    d, out = design(), []
    if (genre, mood) in d["pairs"]:
        out.append((genre, mood))
    if genre in d["genres"] and genre != GENERAL:
        out.append((genre, GENERAL))
    if mood != GENERAL:
        out.append((GENERAL, mood))
    out.append((GENERAL, GENERAL))
    return list(dict.fromkeys(out))


def file_name(bucket: tuple[str, str], variant: int) -> str:
    return f"{bucket[0]}__{bucket[1]}__{variant}.webp"


def available(directory) -> set[str]:
    """Image files that exist AND have provenance (model + created)."""
    d = Path(directory)
    prov = d / "provenance.json"
    try:
        st = prov.stat()
        sig = (st.st_mtime_ns, st.st_size, str(d))
        hit = _cache.get("prov:" + str(d))
        files = None
        if hit and hit[0] == sig:
            files = hit[1]
        else:
            doc = json.loads(prov.read_text(encoding="utf-8"))
            files = {k for k, v in (doc.get("files") or {}).items()
                     if isinstance(v, dict) and v.get("model") and v.get("created") and k.endswith(".webp")}
            _cache["prov:" + str(d)] = (sig, files)
    except (OSError, ValueError, AttributeError):
        return set()
    return {f for f in files if (d / f).is_file()}


def pick(genre_slugs, goal_scores: dict, book_key: int, directory) -> dict | None:
    """-> {file, bucket, variant} or None (no alternative image exists yet: the page then says the cover is unavailable)."""
    have = available(directory)
    if not have:
        return None
    for bucket in chain(pick_genre(genre_slugs), pick_mood(goal_scores or {})):
        variants = [v for v in range(VARIANTS) if file_name(bucket, v) in have]
        if variants:
            v = variants[int(book_key) % len(variants)]
            return {"file": file_name(bucket, v), "bucket": f"{bucket[0]}|{bucket[1]}", "variant": v}
    return None
