"""Search engine behind the «ابحث بما يجول بخاطرك» page.

Two modes share one scoring recipe (ported from the semantic-search project's search.py):

  * semantic - sentence embeddings (paraphrase-multilingual-MiniLM-L12-v2). The query is encoded and compared with the
               precomputed embeddings.npy, then boosted by the nearest book class and by an author named in the query.
  * keyword  - used automatically when sentence-transformers is not installed (or HOROOF_KHATER_MODE=keyword): the same
               recipe, but similarity comes from TF-IDF character n-grams over the same book texts. Less accurate.

Nothing here touches the Horoof database: the page has its own books (data/khater/books.csv).
"""
from __future__ import annotations

import logging
import os
import re
import threading
from pathlib import Path

import numpy as np
import pandas as pd

from .khater_classes import CLASSES, ensure_columns, membership

log = logging.getLogger(__name__)

MODEL_NAME = "paraphrase-multilingual-MiniLM-L12-v2"
AUTHOR_BOOST = 0.25      # a book by an author named in the query
CLASS_BOOST = 0.48       # a book of the class closest to the query's meaning (semantic mode)
KEYWORD_CLASS_BOOST = 0.12   # TF-IDF similarities are on a smaller scale than embedding similarities
MAX_QUERY_CHARS = 200

_EXTRA_CLASS_HINTS = {
    "رومانسي": (
        "رومانسي رومانسية قصة حب رواية عاطفية عشق غرام عاشقين مشاعر حب "
        "romance love story romantic novel relationship affection"
    ),
    "تنمية ذاتية": (
        "تنمية ذاتية تطوير الذات بناء العادات الثقة بالنفس الانضباط النجاح "
        "التحفيز إدارة الوقت الإنتاجية التخلص من التسويف قوة الإرادة شغف "
        "تطوير الشخصية تنظيم الوقت بداية جديدة مهارات حياتية "
        "self-help self improvement habits productivity procrastination discipline motivation personal growth"
    ),
    "سير وتراجم": (
        "سيرة ذاتية مذكرات حياة شخصية أوتوبيوغرافيا ترجمة حياة "
        "biography autobiography memoir life story"
    ),
    "شعر": (
        "شعر قصائد ديوان أبيات شعرية قافية وزن عروض غزل فصيح "
        "poetry poem verse rhyme stanza"
    ),
    "خيال علمي وفانتازيا": (
        "خيال علمي فضاء مستقبل فانتازيا سحر تنانين sci-fi fantasy magic"
    ),
}

_POETRY_RE = re.compile(r"(?:^|\W)(?:شعر|قصائد|ديوان|أبيات|poetry|poem|poems)(?:\W|$)")
_ROMANCE_RE = re.compile(
    r"(?:^|\W)(?:رومانسي|رومانسية|حب|عشق|عاطفية|عاطفي|عاشقين|غرام|romance|romantic|love)(?:\W|$)")
_SELF_HELP_RE = re.compile(
    r"(?:^|\W)(?:تنمية|تطوير الذات|يطور شخصيتي|أغير حياتي|منظم|عادات|ثقة|انضباط|تحفيز|إنتاجية|الإنتاجية|تسويف|شغف|"
    r"أهدافي|كسل|بداية جديدة|الذكاء العاطفي|التواصل|النجاح في الدراسة|self-help|self help|habits|productivity|"
    r"procrastination|motivation|discipline|personal growth)(?:\W|$)")

LANGUAGE_NAMES = {"ar": "العربية", "en": "الإنجليزية", "fr": "الفرنسية", "es": "الإسبانية", "it": "الإيطالية",
                  "de": "الألمانية", "ru": "الروسية", "ja": "اليابانية", "ko": "الكورية", "zh": "الصينية",
                  "tr": "التركية", "pt": "البرتغالية"}
FORMATS = ("audiobook", "paper", "ebook")


class DataUnavailable(RuntimeError):
    """books.csv / embeddings.npy are missing or inconsistent."""


class KhaterEngine:
    def __init__(self, data_dir: str | Path):
        self.data_dir = Path(data_dir)
        self._lock = threading.Lock()
        self._loaded = False
        self.mode = "keyword"
        self.class_boost = CLASS_BOOST

    # ------------------------------------------------------------------ loading
    def load(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            books_csv, emb_npy = self.data_dir / "books.csv", self.data_dir / "embeddings.npy"
            if not books_csv.exists():
                raise DataUnavailable(f"missing {books_csv}")
            df = ensure_columns(pd.read_csv(books_csv))
            for c in ("title", "author", "genre", "description", "tags", "original_language"):
                df[c] = df[c].fillna("").astype(str)
            self.df = df.reset_index(drop=True)
            self.embeddings = None
            if emb_npy.exists():
                emb = np.load(emb_npy)
                if len(emb) != len(self.df):
                    raise DataUnavailable(f"{len(self.df)} books but {len(emb)} embeddings - rebuild embeddings.npy")
                self.embeddings = emb.astype(np.float32, copy=False)

            mem = membership(self.df)
            self.class_names = list(CLASSES)
            self.class_masks = {c: np.asarray(mem[c], dtype=bool) for c in self.class_names}
            self.class_texts = [
                f"{c}. {CLASSES[c].get('phrase', '')} {' '.join(CLASSES[c].get('tags', []))} "
                f"{_EXTRA_CLASS_HINTS.get(c, '')}".strip() for c in self.class_names]
            self.author_rows: dict[str, list[int]] = {}
            for i, a in enumerate(self.df["author"]):
                for part in re.split(r"\s*[|,،&]\s*", a):
                    n = re.sub(r"^د\.?\s*", "", part).strip().lower()
                    if len(n) > 3:
                        self.author_rows.setdefault(n, []).append(i)
            self.formats = [f for f in FORMATS if f in set(self.df.get("format", []))]
            langs = [l for l in self.df.get("language", pd.Series(dtype=str)).dropna().unique()]
            order = {"ar": 0, "en": 1}
            self.languages = sorted(langs, key=lambda l: (order.get(l, 2), l))
            self._model = None
            self._class_embs = None
            self._tfidf = None
            self._init_scorer()
            self._loaded = True

    def _init_scorer(self) -> None:
        forced = (os.environ.get("HOROOF_KHATER_MODE") or "").strip().lower()
        if self.embeddings is not None and forced != "keyword":
            try:
                from sentence_transformers import SentenceTransformer     # heavy import, optional dependency
                name = os.environ.get("HOROOF_KHATER_MODEL") or MODEL_NAME
                model = SentenceTransformer(name)
                model.max_seq_length = 256                                  # must match how embeddings.npy was built
                self._model = model
                self._class_embs = model.encode(self.class_texts, normalize_embeddings=True, batch_size=32,
                                                show_progress_bar=False)
                self.mode, self.class_boost = "semantic", CLASS_BOOST
                log.info("khater: semantic mode (%d books)", len(self.df))
                return
            except Exception as exc:       # not installed, offline without a cached model, out of memory ...
                log.warning("khater: semantic model unavailable (%s); using keyword mode", exc)
        self._build_tfidf()
        self.mode, self.class_boost = "keyword", KEYWORD_CLASS_BOOST
        log.info("khater: keyword mode (%d books)", len(self.df))

    def _build_tfidf(self) -> None:
        from sklearn.feature_extraction.text import TfidfVectorizer
        phrases = [self._class_phrase(i) for i in range(len(self.df))]
        texts = [f"{p}{t}. {a}. {g}. {tg}. {d}" for p, t, a, g, tg, d in zip(
            phrases, self.df["title"], self.df["author"], self.df["genre"], self.df["tags"], self.df["description"])]
        vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), min_df=2, sublinear_tf=True, max_features=250000)
        docs = vec.fit_transform(texts)
        self._tfidf = (vec, docs, vec.transform(self.class_texts))

    def _class_phrase(self, i: int) -> str:
        ph = [CLASSES[c]["phrase"] for c in self.class_names if self.class_masks[c][i]]
        return ("الصنف: " + "، ".join(ph) + ". ") if ph else ""

    # ------------------------------------------------------------------ scoring
    def _author_boost(self, query: str) -> np.ndarray:
        q = query.lower()
        found = [n for n in self.author_rows
                 if n in q and re.search(rf"(?<!\w)[لوبفك]?{re.escape(n)}(?!\w)", q)]
        found = [n for n in found if not any(n != m and n in m for m in found)]
        boost = np.zeros(len(self.df), dtype=np.float32)
        for n in found:
            boost[self.author_rows[n]] = AUTHOR_BOOST
        return boost

    def _class_boost(self, query: str, intent: np.ndarray) -> np.ndarray:
        idx = {name: i for i, name in enumerate(self.class_names)}
        q_low = query.lower()
        sc = intent.copy()
        for ci, c in enumerate(self.class_names):
            kw = CLASSES[c].get("kw")
            if kw and re.search(kw, q_low):
                sc[ci] += 0.35
        poetry, romance, self_help = (bool(r.search(q_low)) for r in (_POETRY_RE, _ROMANCE_RE, _SELF_HELP_RE))
        if poetry and "شعر" in idx:
            sc[idx["شعر"]] += 0.55
        if romance and not poetry and "رومانسي" in idx:
            sc[idx["رومانسي"]] += 0.45
            for leak in ("رعب وتشويق", "بوليسي وغموض"):
                if leak in idx:
                    sc[idx[leak]] -= 0.25
        if self_help and not romance and not poetry and "تنمية ذاتية" in idx:
            sc[idx["تنمية ذاتية"]] += 0.50
            for leak in ("أعمال ومال", "أطفال وناشئة", "علم نفس", "سفر ورحلات", "علوم وتعليم"):
                if leak in idx:
                    sc[idx[leak]] -= 0.25
        best = self.class_names[int(np.argmax(sc))]
        out = np.zeros(len(self.df), dtype=np.float32)
        out[self.class_masks[best]] = self.class_boost
        return out

    def scores(self, query: str) -> np.ndarray:
        if self.mode == "semantic":
            q = self._model.encode([query], normalize_embeddings=True, show_progress_bar=False)[0]
            sim = (self.embeddings @ q).astype(np.float32)
            intent = self._class_embs @ q
        else:
            vec, docs, class_vecs = self._tfidf
            qv = vec.transform([query])
            sim = (docs @ qv.T).toarray().ravel().astype(np.float32)
            intent = (class_vecs @ qv.T).toarray().ravel()
        return sim + self._class_boost(query, np.asarray(intent, dtype=np.float32)) + self._author_boost(query)

    # ------------------------------------------------------------------ public search
    def search(self, query: str, fmt: str | None = None, lang: str | None = None,
               category: str | None = None, top_k: int = 24) -> list[dict]:
        self.load()
        query = (query or "").strip()[:MAX_QUERY_CHARS]
        if len(query) < 2:
            return []
        scores = self.scores(query)
        fmt_col = self.df["format"].astype(str).to_numpy() if "format" in self.df else None
        lang_col = self.df["language"].astype(str).to_numpy() if "language" in self.df else None
        mask = np.ones(len(self.df), dtype=bool)
        if fmt and fmt_col is not None:
            mask &= fmt_col == fmt
        if lang and lang_col is not None:
            mask &= lang_col == lang
        if category in self.class_masks:
            mask &= self.class_masks[category]
        order = [int(i) for i in np.argsort(-scores) if mask[i]][:top_k]
        return [self._item(i, float(scores[i])) for i in order]

    def _item(self, i: int, score: float) -> dict:
        row = self.df.iloc[i]
        def text(col):
            v = row.get(col)
            return "" if v is None or (isinstance(v, float) and np.isnan(v)) else str(v).strip()
        cover = text("cover_url")
        if cover.startswith("http://"):
            cover = "https://" + cover[len("http://"):]
        link = text("link")
        if not link.startswith(("http://", "https://")):
            link = ""
        return {
            "id": i, "score": round(score, 3),
            "title": text("title"), "authors": text("author"),
            "format": text("format"), "language": text("language"),
            "categories": [c for c in self.class_names if self.class_masks[c][i]][:2],
            "description": text("description"), "price": text("price"), "currency": text("currency"),
            "cover_url": cover, "link": link,
        }


_engines: dict[str, KhaterEngine] = {}
_engines_lock = threading.Lock()


def get_engine(data_dir: str | Path) -> KhaterEngine:
    key = str(Path(data_dir).resolve())
    with _engines_lock:
        if key not in _engines:
            _engines[key] = KhaterEngine(key)
        return _engines[key]
