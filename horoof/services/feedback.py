"""Website-satisfaction ratings (separate from book ratings) and the admin analytics over them."""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta, timezone
from ..i18n import N_, t

SCORES = (1, 2, 3, 4, 5)
LABELS = {1: N_("سيئ جدًا"), 2: N_("ضعيف"), 3: N_("مقبول"), 4: N_("جيد"), 5: N_("ممتاز")}
MAX_COMMENT = 500
PAGE_SIZE = 15
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class FeedbackError(ValueError):
    """Message is safe to show to the visitor (Arabic)."""


def guest_hash(token: str, secret: str) -> str:
    return hashlib.sha256(f"{secret}|guest-feedback|{token}".encode()).hexdigest()


def validate(rating, comment) -> tuple[int, str]:
    if isinstance(rating, bool) or not isinstance(rating, int) or rating not in SCORES:
        raise FeedbackError(t("التقييم يجب أن يكون رقمًا من ١ إلى ٥."))
    if comment is None:
        comment = ""
    if not isinstance(comment, str):
        raise FeedbackError(t("التعليق غير صالح."))
    comment = _CONTROL.sub("", comment).strip()
    if len(comment) > MAX_COMMENT:
        raise FeedbackError(t("التعليق طويل جدًا (الحد {n} حرف).", n=MAX_COMMENT))
    return rating, comment


def _identity(user_id, guest_key):
    if (user_id is None) == (guest_key is None):
        raise ValueError("exactly one of user_id / guest_key is required")
    return ("user_id", user_id) if user_id is not None else ("guest_key", guest_key)


def get_own(conn, user_id=None, guest_key=None):
    col, val = _identity(user_id, guest_key)
    row = conn.execute(f"SELECT rating, comment, updated_at FROM site_feedback WHERE {col}=?", (val,)).fetchone()
    return None if row is None else dict(row)


def save(conn, rating, comment, user_id=None, guest_key=None) -> bool:
    """Insert or update the single current rating. Returns True when an existing rating was updated."""
    rating, comment = validate(rating, comment)
    col, val = _identity(user_id, guest_key)
    existed = conn.execute(f"SELECT 1 FROM site_feedback WHERE {col}=?", (val,)).fetchone() is not None
    conn.execute(
        f"INSERT INTO site_feedback({col}, rating, comment) VALUES (?,?,?) "
        f"ON CONFLICT({col}) WHERE {col} IS NOT NULL DO UPDATE SET rating=excluded.rating, "
        f"comment=excluded.comment, updated_at=datetime('now')", (val, rating, comment))
    conn.commit()
    return existed


# ---- admin analytics -------------------------------------------------------------------------
RANGES = {"all": N_("كل التواريخ"), "today": N_("اليوم"), "7": N_("آخر ٧ أيام"), "30": N_("آخر ٣٠ يومًا"), "90": N_("آخر ٩٠ يومًا"),
          "custom": N_("نطاق مخصّص")}


def _parse_day(text: str) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text or ""):
        raise FeedbackError(t("صيغة التاريخ يجب أن تكون سنة-شهر-يوم (مثل 2026-10-18)."))
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise FeedbackError(t("تاريخ غير صالح.")) from None


def parse_range(args, today: date | None = None):
    """Returns (key, start, end_exclusive, error). `start`/`end_exclusive` are 'YYYY-MM-DD HH:MM:SS' (UTC) or None.
    On invalid input the result falls back to all dates and `error` explains why."""
    today = today or datetime.now(timezone.utc).date()
    key = args.get("range", "all")
    if key not in RANGES:
        return "all", None, None, t("نطاق غير معروف؛ عُرضت كل التواريخ.")
    fmt = lambda d: d.strftime("%Y-%m-%d 00:00:00")
    if key == "all":
        return key, None, None, None
    if key == "today":
        return key, fmt(today), fmt(today + timedelta(days=1)), None
    if key in ("7", "30", "90"):
        return key, fmt(today - timedelta(days=int(key) - 1)), fmt(today + timedelta(days=1)), None
    start_txt, end_txt = (args.get("from") or "").strip(), (args.get("to") or "").strip()
    try:
        if not start_txt and not end_txt:
            raise FeedbackError(t("اختر تاريخ بداية أو نهاية على الأقل."))
        start = _parse_day(start_txt) if start_txt else None
        end = _parse_day(end_txt) if end_txt else None
        if start and end and start > end:
            raise FeedbackError(t("تاريخ البداية بعد تاريخ النهاية."))
    except FeedbackError as exc:
        return "all", None, None, t("{exc} عُرضت كل التواريخ.", exc=exc)
    return key, fmt(start) if start else None, fmt(end + timedelta(days=1)) if end else None, None


def _where(start, end):
    clauses, params = [], []
    if start:
        clauses.append("updated_at >= ?"); params.append(start)
    if end:
        clauses.append("updated_at < ?"); params.append(end)
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def summary(conn, start=None, end=None) -> dict:
    where, params = _where(start, end)
    row = conn.execute(f"SELECT COUNT(*) n, AVG(rating) a FROM site_feedback{where}", params).fetchone()
    counts = {s: 0 for s in SCORES}
    for r in conn.execute(f"SELECT rating, COUNT(*) n FROM site_feedback{where} GROUP BY rating", params):
        counts[r["rating"]] = r["n"]
    total = row["n"]
    dist = [{"score": s, "label": t(LABELS[s]), "count": counts[s], "share": (counts[s] / total if total else 0.0)}
            for s in reversed(SCORES)]
    span = conn.execute("SELECT MIN(updated_at) a, MAX(updated_at) b FROM site_feedback").fetchone()
    return {"total": total, "average": row["a"], "distribution": dist,
            "first": span["a"], "last": span["b"]}


def recent(conn, start=None, end=None, page=1) -> dict:
    """Newest first. Deliberately exposes no user name, e-mail or id: only 'signed-in' vs 'guest'."""
    where, params = _where(start, end)
    total = conn.execute(f"SELECT COUNT(*) FROM site_feedback{where}", params).fetchone()[0]
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(1, page), pages)
    rows = conn.execute(
        f"SELECT rating, comment, created_at, updated_at, user_id IS NOT NULL AS signed_in FROM site_feedback{where} "
        f"ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?", params + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
    return {"rows": [dict(r) for r in rows], "page": page, "pages": pages, "total": total}
