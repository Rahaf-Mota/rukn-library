"""Genre vocabulary, tag cleaning and the reading-level heuristic.

Goodbooks-10k has no genre column, only user "shelf" tags. We map clean tags to a
small curated genre list. Reading level is NOT in the dataset either: it is a
documented heuristic (see docs/DATASET.md) that an admin can override per book.
"""
from __future__ import annotations

import re
from typing import Iterable, Mapping

# (slug, Arabic name, English name, tag aliases)
GENRES: list[tuple[str, str, str, frozenset[str]]] = [
    ('cat-01', 'تنمية ذاتية', 'Self-Development',
     frozenset({'habits', 'inspirational', 'motivation', 'personal-development', 'personal-growth', 'productivity', 'self-development', 'self-help', 'self-improvement', 'success', 'تنمية-ذاتية', 'تنمية-ذاتية-وتطوير-مهارات'})),
    ('cat-02', 'أعمال ومال', 'Business & Finance',
     frozenset({'business', 'business-&-economics', 'business-&-personal-finance', 'economics', 'entrepreneurship', 'finance', 'leadership', 'management', 'startups'})),
    ('cat-03', 'بوليسي وغموض', 'Mystery & Crime',
     frozenset({'crime', 'crime-&-thrillers', 'detective', 'espionage', 'mysteries-&-thrillers', 'mystery', 'mystery-thriller', 'noir', 'spy', 'أدب-بوليسي-وغموض', 'تحقيق', 'جريمة'})),
    ('cat-04', 'رعب وتشويق', 'Horror & Thriller',
     frozenset({'horror', 'suspense', 'thriller', 'رعب', 'رعب-وتشويق'})),
    ('cat-05', 'تاريخ', 'History',
     frozenset({'ancient-history', 'historical', 'historical-fiction', 'history', 'war', 'world-history', 'تاريخ-وسير', 'تاريخي'})),
    ('cat-06', 'خيال علمي وفانتازيا', 'Sci-Fi & Fantasy',
     frozenset({'dystopia', 'dystopian', 'epic-fantasy', 'fantasy', 'high-fantasy', 'magic', 'sci-fi', 'sci-fi-&-fantasy', 'science-fiction', 'scifi', 'sf', 'urban-fantasy', 'خيال-علمي', 'فانتازيا'})),
    ('cat-07', 'رومانسي', 'Romance',
     frozenset({'chick-lit', 'contemporary-romance', 'historical-romance', 'love', 'love-story', 'romance', 'رومانسي', 'عاطفي'})),
    ('cat-08', 'علم نفس', 'Psychology',
     frozenset({'mindfulness', 'psychology', 'علم-النفس-والعلاقات'})),
    ('cat-09', 'دين وإسلاميات', 'Religion & Islam',
     frozenset({'islam', 'islamic', 'religion', 'religion-&-spirituality', 'spirituality', 'إسلامي', 'دين-وإسلاميات', 'ديني'})),
    ('cat-10', 'فلسفة وفكر', 'Philosophy & Thought',
     frozenset({'ethics', 'philosophy', 'wisdom', 'فكر-وتأملات-وأدب', 'فلسفة-وفكر', 'فلسفي'})),
    ('cat-11', 'سير وتراجم', 'Biographies & Memoirs',
     frozenset({'autobiography', 'biographies-&-memoirs', 'biography', 'biography-&-autobiography', 'memoir'})),
    ('cat-12', 'أطفال وناشئة', 'Kids & Young Adults',
     frozenset({'children', 'childrens', 'juvenile-fiction', 'juvenile-nonfiction', 'kids-&-young-adults', 'middle-grade', 'teen', 'ya', 'young-adult'})),
    ('cat-13', 'أدب ساخر', 'Satire & Comedy',
     frozenset({'comedy', 'humor', 'satire', 'أدب-ساخر', 'ساخر', 'كوميدي'})),
    ('cat-14', 'شعر', 'Poetry',
     frozenset({'arabic-poetry', 'poems', 'poetry', 'poets,-arab', 'شعر'})),
    ('cat-15', 'سياسة', 'Politics',
     frozenset({'political-science', 'politics', 'سياسة-وفكر-سياسي', 'سياسي'})),
    ('cat-16', 'روايات وأدب عام', 'Novels & General Literature',
     frozenset({'american-literature', 'arab', 'arabic', 'arabic-fiction', 'arabic-literature', 'chinese-fiction', 'chinese-literature', 'classic', 'classics', 'contemporary', 'fiction', 'literary-collections', 'literary-fiction', 'novel', 'novels', 'popular-literature', 'world-literature', 'young-adult-fiction', 'روايات-وقصص-وأدب-عام'})),
    ('cat-17', 'نقد أدبي ولغة', 'Literary Criticism & Language',
     frozenset({'arabic-language', 'authors,-arab', 'foreign-language-study', 'language', 'language-arts-&-disciplines', 'languages', 'literary-criticism', 'أدب-ونقد-ولغة'})),
    ('cat-18', 'علوم وتعليم', 'Science & Education',
     frozenset({'artificial-intelligence', 'astronomy', 'biology', 'computer-science', 'computers', 'education', 'evolution', 'mathematics', 'neuroscience', 'physics', 'popular-science', 'programming', 'reference', 'science', 'science-&-nature', 'social-science', 'software', 'space', 'study-aids', 'technology', 'technology-&-engineering'})),
    ('cat-19', 'سفر ورحلات', 'Travel & Adventure',
     frozenset({'adventure', 'travel', 'travel-&-adventure', 'أدب-رحلات'})),
    ('cat-20', 'فنون وقصص مصورة', 'Arts & Graphic Novels',
     frozenset({'arabic-drama', 'architecture', 'architecture,-domestic', 'art', 'comics', 'comics-&-graphic-novels', 'drama', 'graphic-novels', 'music', 'performing-arts'})),
    ('cat-21', 'صحة وأسرة وعلاقات', 'Health, Family & Relationships',
     frozenset({'body,-mind-&-spirit', 'family', 'family-&-relationships', 'health', 'health-&-fitness', 'man-woman-relationships', 'medical', 'relationships'})),
    ('cat-22', 'رياضة وهوايات وطبخ', 'Sports, Hobbies & Cooking',
     frozenset({'cooking', 'gardening', 'sports', 'sports-&-outdoors'})),
]
GENRE_BY_SLUG = {g[0]: g for g in GENRES}

READING_LEVELS = [
    ("beginner", "مبتدئ", "Beginner"),
    ("intermediate", "متوسط", "Intermediate"),
    ("advanced", "متقدم", "Advanced"),
]
LEVEL_INDEX = {slug: i for i, (slug, _, _) in enumerate(READING_LEVELS)}

# Shelf tags that carry no information about the book itself.
TAG_STOPLIST = frozenset({
    "to-read", "currently-reading", "favorites", "favourites", "favorite", "favourite", "faves", "owned",
    "books-i-own", "default", "my-books", "library", "kindle", "ebook", "e-book", "ebooks", "audiobook",
    "audiobooks", "audio", "wish-list", "wishlist", "own", "owned-books", "read", "re-read", "reread",
    "to-buy", "finished", "dnf", "abandoned", "did-not-finish", "book-club", "gave-up", "unread", "tbr",
    "all-time-favorites", "have", "i-own", "to-read-fiction", "books", "novels-i-own", "audible",
})
_YEARISH = re.compile(r"^(read-in-\d{4}|\d{4}-reads?|\d{4}|\d+-stars?|\d+-star)$")


def clean_tag(tag: object) -> str | None:
    """Normalise a shelf tag; return None for noise like 'to-read' or '2015-reads'."""
    if tag is None:
        return None
    value = re.sub(r"[\s_]+", "-", str(tag).strip().lower())
    value = value.strip("-")
    if not value or len(value) > 40 or value in TAG_STOPLIST or _YEARISH.match(value):
        return None
    return value


def genres_for(tags: Iterable[str], language_code: str = "") -> list[str]:
    tag_set = set(tags)
    found = [slug for slug, _, _, aliases in GENRES if tag_set & aliases]
    if (language_code or "").lower() in {"ara", "ar", "arabic"} and "arabic-literature" not in found:
        found.append("arabic-literature")
    return found


_BEGINNER = frozenset({"young-adult", "ya", "children", "childrens", "middle-grade", "picture-books",
                       "comics", "graphic-novels", "humor", "chick-lit", "teen"})
_ADVANCED = frozenset({"philosophy", "academic", "economics", "mathematics", "physics", "classics",
                       "world-literature", "literary-fiction"})


def infer_reading_level(tags: Iterable[str]) -> str:
    """Heuristic only: beginner/advanced shelf tags decide, otherwise 'intermediate'."""
    tag_set = set(tags)
    easy, hard = bool(tag_set & _BEGINNER), bool(tag_set & _ADVANCED)
    if easy and not hard:
        return "beginner"
    if hard and not easy:
        return "advanced"
    return "intermediate"


def level_distance(a: str | None, b: str | None) -> int:
    if a not in LEVEL_INDEX or b not in LEVEL_INDEX:
        return 0
    return abs(LEVEL_INDEX[a] - LEVEL_INDEX[b])


def top_clean_tags(tag_counts: Mapping[str, int], limit: int = 30) -> dict[str, int]:
    """Clean raw tag->count pairs, merge duplicates, keep the `limit` most used."""
    merged: dict[str, int] = {}
    for raw, count in tag_counts.items():
        tag = clean_tag(raw)
        if tag:
            merged[tag] = merged.get(tag, 0) + int(count)
    ordered = sorted(merged.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return dict(ordered)
