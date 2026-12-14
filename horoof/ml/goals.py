"""Reading goals and the rule-based mapping from book metadata to goals.

The Goodbooks dataset has no mood/goal labels, so this module builds them from
what the data does contain: shelf tags, the title and (when present) the
description. The method is deliberately simple and transparent:

    raw   = sum(tag matches) + 0.5 * (distinct keyword matches in title/description)
    score = 1 - exp(-raw / 2)          # saturating, in [0, 1)

* a tag listed in the goal's ``tag_hints`` counts 1.0; a tag containing a goal
  keyword as one of its hyphen-separated parts counts 0.5;
* the matched tags/keywords are returned as *evidence* and stored, so every
  explanation shown to a user can point at real metadata.

Limitations (also in docs/ALGORITHMS.md): keyword rules are language-dependent,
shelf tags are noisy, and a goal is "what the book is usually read for", not a
claim about any reader's mental state. Admins can edit goals, keywords, tag
hints and individual book mappings (source = 'manual' is never overwritten).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping

from .textutil import tokenize


@dataclass(frozen=True)
class GoalDef:
    slug: str
    name_ar: str
    name_en: str
    description_ar: str
    icon: str
    keywords: tuple[str, ...]
    tag_hints: tuple[str, ...] = field(default_factory=tuple)


GOALS: list[GoalDef] = [
    GoalDef(
        "motivation", "تحفيز وتطوير الذات", "Motivation & growth",
        "كتب تبني عادات أفضل وتدفعك لتحقيق أهدافك.", "flame",
        ("motivation", "habit", "habits", "discipline", "success", "growth", "goals", "mindset", "purpose",
         "resilience", "inspire", "confidence", "تحفيز", "عادات", "نجاح", "تطوير", "انجاز", "عزيمه", "ثقه",
         "هدف", "الهام", "انضباط"),
        ("self-help", "personal-development", "motivation", "inspirational", "productivity", "habits",
         "self-improvement", "success", "leadership", "mindset", "personal-growth"),
    ),
    GoalDef(
        "relax", "استرخاء وقراءة هادئة", "Relax & calm",
        "قراءة خفيفة ودافئة تهدّئ إيقاع يومك.", "leaf",
        ("calm", "gentle", "peaceful", "heartwarming", "cozy", "serene", "mindful", "nature", "garden",
         "quiet", "comfort", "هدوء", "سكينه", "دافئ", "بسيط", "طبيعه", "تامل", "لطيف", "حديقه"),
        ("cozy", "feel-good", "relaxing", "comfort-read", "nature", "mindfulness", "poetry", "childrens",
         "heartwarming", "slice-of-life", "light-reads", "spirituality", "short-stories"),
    ),
    GoalDef(
        "skill", "تعلّم مهارة جديدة", "Learn a skill",
        "أدلة عملية وأفكار قابلة للتطبيق في عملك وحياتك.", "tool",
        ("learn", "skill", "guide", "practical", "techniques", "programming", "code", "startup", "business",
         "strategy", "writing", "communicate", "تعلم", "مهاره", "دليل", "عملي", "برمجه", "اعمال", "ريادة",
         "تقنيات", "استراتيجيه", "كتابه"),
        ("business", "technology", "programming", "education", "learning", "productivity", "writing",
         "entrepreneurship", "how-to", "reference", "computer-science", "finance", "economics",
         "communication", "design", "software", "startups"),
    ),
    GoalDef(
        "science", "علوم وتكنولوجيا", "Science & technology",
        "من الكون إلى الذكاء الاصطناعي: أفكار تفتح العقل.", "atom",
        ("universe", "space", "physics", "evolution", "genes", "brain", "intelligence", "quantum",
         "technology", "future", "robot", "cosmos", "كون", "فضاء", "فيزياء", "تطور", "ذكاء", "تقنيه",
         "مستقبل", "دماغ", "جينات"),
        ("science", "technology", "physics", "astronomy", "space", "biology", "popular-science",
         "science-fiction", "artificial-intelligence", "mathematics", "evolution", "neuroscience",
         "computer-science"),
    ),
    GoalDef(
        "adventure", "مغامرة وتشويق", "Adventure & suspense",
        "رحلات وألغاز وأحداث تشدّك حتى آخر صفحة.", "compass",
        ("journey", "quest", "danger", "mystery", "murder", "detective", "survive", "escape", "secret",
         "treasure", "expedition", "chase", "مغامره", "رحله", "جريمه", "لغز", "غموض", "تشويق", "مطارده",
         "كنز", "نجاه", "سر"),
        ("adventure", "thriller", "mystery", "crime", "suspense", "fantasy", "survival", "detective",
         "dystopian", "action", "espionage", "spy"),
    ),
    GoalDef(
        "romance", "رومانسية وروايات", "Romance & fiction",
        "قصص حب وعلاقات إنسانية تلمس القلب.", "heart",
        ("love", "romance", "heart", "marriage", "passion", "relationship", "affection", "couple",
         "حب", "عشق", "قلب", "زواج", "عاطفه", "علاقه", "اسره", "غرام"),
        ("romance", "love", "love-story", "historical-romance", "contemporary-romance", "chick-lit",
         "coming-of-age", "family"),
    ),
    GoalDef(
        "history", "تاريخ وثقافة", "History & culture",
        "حضارات وسير وأفكار تشرح كيف وصل العالم إلى ما هو عليه.", "landmark",
        ("history", "empire", "civilization", "war", "ancient", "revolution", "culture", "heritage", "memoir",
         "century", "تاريخ", "حضاره", "امبراطوريه", "حرب", "ثقافه", "تراث", "ثوره", "سيره", "قرن", "اندلس"),
        ("history", "historical-fiction", "biography", "memoir", "culture", "politics", "anthropology", "war",
         "ancient-history", "world-history"),
    ),
]

GOAL_BY_SLUG = {g.slug: g for g in GOALS}


def _keyword_tokens(keywords) -> set[str]:
    out: set[str] = set()
    for kw in keywords:
        out.update(tokenize(kw, keep_stopwords=True))
    return out


@dataclass(frozen=True)
class CompiledGoal:
    slug: str
    kw_tokens: frozenset
    hints: frozenset


def _field(goal, name):
    return getattr(goal, name) if hasattr(goal, name) else goal[name]


def compile_goals(goals=GOALS) -> list[CompiledGoal]:
    """Pre-tokenise goal keywords once (goals may be GoalDef objects or DB-row dicts)."""
    return [
        CompiledGoal(_field(g, "slug"), frozenset(_keyword_tokens(_field(g, "keywords"))),
                     frozenset(_field(g, "tag_hints")))
        for g in goals
    ]


def score_goal(
    tags: Mapping[str, int],
    text_tokens: set[str],
    goal: CompiledGoal,
    max_tags: int = 30,
) -> tuple[float, list[str]]:
    """Score one goal for one book. Returns (score in [0,1), evidence list)."""
    ranked = sorted(tags.items(), key=lambda kv: -kv[1])[:max_tags]
    raw = 0.0
    evidence: list[str] = []
    for tag, _count in ranked:
        if tag in goal.hints:
            raw += 1.0
            evidence.append(tag)
        elif any(part in goal.kw_tokens for part in tag.split("-")):
            raw += 0.5
            evidence.append(tag)
    for token in sorted(text_tokens & goal.kw_tokens):
        raw += 0.5
        evidence.append(token)
    score = 1.0 - math.exp(-raw / 2.0)
    return round(score, 4), evidence[:8]


def score_goals(
    tags: Mapping[str, int],
    text: str,
    goals=GOALS,
    compiled: list[CompiledGoal] | None = None,
) -> dict[str, tuple[float, list[str]]]:
    """Score every goal for one book. Pass `compiled` to avoid re-tokenising keywords per book."""
    compiled = compiled or compile_goals(goals)
    text_tokens = set(tokenize(text, keep_stopwords=True))
    return {g.slug: score_goal(tags, text_tokens, g) for g in compiled}


def goal_query_text(goal_slugs, goals=GOAL_BY_SLUG) -> str:
    """Text used as a TF-IDF 'query' for the selected goals (their keywords and tag hints)."""
    parts: list[str] = []
    for slug in goal_slugs:
        goal = goals.get(slug)
        if goal is None:
            continue
        keywords = goal.keywords if hasattr(goal, "keywords") else goal["keywords"]
        hints = goal.tag_hints if hasattr(goal, "tag_hints") else goal["tag_hints"]
        parts.extend(keywords)
        parts.extend(h.replace("-", " ") for h in hints)
    return " ".join(parts)
