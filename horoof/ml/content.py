"""Content-based filtering: TF-IDF + optional dense semantic embeddings (SentenceTransformer)."""
from __future__ import annotations

from typing import Iterable, Mapping, Sequence

import numpy as np
from scipy import sparse
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import normalize

from .textutil import analyze

DEFAULT_EMBEDDING_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
_ST_CACHE: dict[str, object] = {}


def _get_st_model(model_name: str = DEFAULT_EMBEDDING_MODEL):
    if model_name in _ST_CACHE:
        return _ST_CACHE[model_name]
    try:
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(model_name)
        _ST_CACHE[model_name] = model
        return model
    except Exception:
        return None


def _l2_normalize_rows(arr: np.ndarray) -> np.ndarray:
    arr = np.asarray(arr, dtype=np.float32)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms = np.where(norms == 0, 1.0, norms)
    return arr / norms


def book_document(title: str, authors: str, description: str, tags: Mapping[str, int],
                  genre_slugs: Iterable[str] = ()) -> str:
    """One text document per book. Title is repeated (it is the strongest signal), the most-used
    shelf tags are repeated more than rare ones, and genre names are appended."""
    ranked = sorted(tags.items(), key=lambda kv: -kv[1])
    tag_words: list[str] = []
    for rank, (tag, _count) in enumerate(ranked[:25]):
        repeat = 3 if rank < 5 else 2 if rank < 15 else 1
        tag_words.extend([tag.replace("-", " ")] * repeat)
    genre_words = [g.replace("-", " ") for g in genre_slugs]
    return " ".join([title, title, authors or "", description or "", *tag_words, *genre_words])


class ContentModel:
    def __init__(
        self,
        vectorizer: TfidfVectorizer,
        matrix: sparse.csr_matrix,
        book_ids: Sequence[int],
        embeddings: np.ndarray | None = None,
        embedding_model_name: str = DEFAULT_EMBEDDING_MODEL,
    ):
        self.vectorizer = vectorizer
        self.matrix = matrix.tocsr()                  # rows are L2-normalised
        self.book_ids = np.asarray(book_ids, dtype=int)
        self.row_of = {int(b): i for i, b in enumerate(self.book_ids)}
        self.embedding_model_name = embedding_model_name
        if embeddings is not None and len(embeddings) == len(self.book_ids):
            self.embeddings: np.ndarray | None = _l2_normalize_rows(embeddings)
        else:
            self.embeddings = None

    @classmethod
    def fit(
        cls,
        documents: Sequence[str],
        book_ids: Sequence[int],
        embeddings: np.ndarray | None = None,
        embedding_model_name: str = DEFAULT_EMBEDDING_MODEL,
    ) -> "ContentModel":
        vectorizer = TfidfVectorizer(analyzer=analyze, sublinear_tf=True, max_df=0.85, norm="l2")
        matrix = vectorizer.fit_transform(documents)
        return cls(vectorizer, matrix, book_ids, embeddings=embeddings, embedding_model_name=embedding_model_name)

    def with_embeddings(self, embeddings: np.ndarray | None, model_name: str = DEFAULT_EMBEDDING_MODEL) -> "ContentModel":
        return ContentModel(
            self.vectorizer,
            self.matrix,
            self.book_ids,
            embeddings=embeddings,
            embedding_model_name=model_name,
        )

    # -- scoring ------------------------------------------------------------------------------
    def profile(self, weights: Mapping[int, float]):
        """Weighted mean of the liked books' vectors (L2-normalised). None if no usable book."""
        rows, w = [], []
        for book_id, weight in weights.items():
            row = self.row_of.get(int(book_id))
            if row is not None and weight > 0:
                rows.append(row)
                w.append(float(weight))
        if not rows:
            return None
        w_arr = np.asarray(w, dtype=np.float32)
        if self.embeddings is not None:
            vec = (w_arr[None, :] @ self.embeddings[rows]).ravel()
            norm = float(np.linalg.norm(vec))
            return vec / norm if norm > 0 else None
        vec = sparse.csr_matrix(w_arr[None, :]) @ self.matrix[rows]
        return normalize(vec)

    def cosine_to(self, vector) -> np.ndarray:
        """Cosine similarity between a (normalised) vector and every book."""
        if self.embeddings is not None and isinstance(vector, np.ndarray):
            v = np.asarray(vector, dtype=np.float32).ravel()
            norm = float(np.linalg.norm(v))
            if norm > 0:
                v = v / norm
            return (self.embeddings @ v).ravel()
        if sparse.issparse(vector):
            return np.asarray((self.matrix @ vector.T).todense()).ravel()
        v = np.asarray(vector, dtype=np.float32).ravel()
        return np.asarray((self.matrix @ sparse.csr_matrix(v).T).todense()).ravel()

    def query_scores(self, text: str) -> np.ndarray:
        """Semantic similarity via SentenceTransformer when embeddings exist, with TF-IDF fallback."""
        if not text or not text.strip():
            return np.zeros(len(self.book_ids), dtype=np.float32)
        if self.embeddings is not None:
            st_model = _get_st_model(self.embedding_model_name)
            if st_model is not None:
                q_emb = st_model.encode([text], normalize_embeddings=True, convert_to_numpy=True)[0].astype(np.float32)
                if q_emb.shape[0] == self.embeddings.shape[1]:
                    return (self.embeddings @ q_emb).ravel()
        vec = self.vectorizer.transform([text])
        if vec.nnz == 0:
            return np.zeros(len(self.book_ids))
        return self.cosine_to(normalize(vec))

    def similar_to(self, book_id: int, n: int = 10, exclude: Iterable[int] = ()) -> list[tuple[int, float]]:
        row = self.row_of.get(int(book_id))
        if row is None:
            return []
        if self.embeddings is not None:
            sims = (self.embeddings @ self.embeddings[row]).ravel().astype(float)
        else:
            sims = self.cosine_to(self.matrix[row])
        sims[row] = -1.0
        for other in exclude:
            idx = self.row_of.get(int(other))
            if idx is not None:
                sims[idx] = -1.0
        order = np.argsort(-sims)[:n]
        return [(int(self.book_ids[i]), float(sims[i])) for i in order if sims[i] > 0]

    def pairwise_similarity(self, book_ids: Sequence[int]) -> np.ndarray:
        rows = [self.row_of[int(b)] for b in book_ids if int(b) in self.row_of]
        if self.embeddings is not None:
            sub = self.embeddings[rows]
            return np.asarray(sub @ sub.T, dtype=float)
        sub = self.matrix[rows]
        return np.asarray((sub @ sub.T).todense())
