"""Arabic/English text helpers shared by search, TF-IDF and goal matching."""
from __future__ import annotations

import re
import unicodedata

_DIACRITICS = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭ]")
_TRANSLATE = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ئ": "ي", "ؤ": "و", "ة": "ه", "ـ": "",
})
_TOKEN = re.compile(r"\w+", re.UNICODE)
_PAREN = re.compile(r"\([^)]*\)|\[[^\]]*\]")

STOPWORDS = frozenset(
    "a an and are as at be by for from has have in is it its of on or that the this to was were with "
    "book books novel story "
    "في من على الى عن مع هذا هذه ذلك التي الذي هو هي كان كانت او ان لا ما كتاب رواية".split()
)


def normalize_text(text: object) -> str:
    """Lower-case, strip Arabic diacritics/tatweel and unify common letter variants."""
    if text is None:
        return ""
    value = unicodedata.normalize("NFKC", str(text))
    value = _DIACRITICS.sub("", value).translate(_TRANSLATE).lower()
    return re.sub(r"\s+", " ", value).strip()


def _strip_al(token: str) -> str:
    # "الحب" -> "حب": light prefix stripping so Arabic keywords match with or without "ال".
    return token[2:] if token.startswith("ال") and len(token) > 4 else token


def tokenize(text: object, keep_stopwords: bool = False) -> list[str]:
    tokens = [_strip_al(t) for t in _TOKEN.findall(normalize_text(text))]
    tokens = [t for t in tokens if len(t) > 1 and not t.isdigit()]
    if not keep_stopwords:
        tokens = [t for t in tokens if t not in STOPWORDS]
    return tokens


def analyze(text: object) -> list[str]:
    """Analyzer for TfidfVectorizer: unigrams + bigrams (top-level so it can be pickled)."""
    tokens = tokenize(text)
    return tokens + [f"{a} {b}" for a, b in zip(tokens, tokens[1:])]


def title_key(title: str, authors: str = "") -> str:
    """Key used to collapse duplicate editions of the same work in result lists."""
    base = _PAREN.sub(" ", title or "")
    base = re.sub(r"[^\w\s]", " ", normalize_text(base))
    first_author = normalize_text((authors or "").split(",")[0])
    return re.sub(r"\s+", " ", f"{base} | {first_author}").strip()


_AR_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def ar_digits(value: object) -> str:
    return str(value).translate(_AR_DIGITS)
