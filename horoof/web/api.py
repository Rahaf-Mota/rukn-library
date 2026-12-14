"""JSON endpoints used by the page scripts (rate, favourite, reading status, search, recommendations)."""
from __future__ import annotations

import hashlib
import secrets

from flask import Blueprint, current_app, g, jsonify, request, session

from ..services import books as books_svc
from ..services import feedback as feedback_svc
from ..services import users as users_svc
from .common import LoginThrottle, login_required
from .pages import recommend_for_request
from ..i18n import t

bp = Blueprint("api", __name__, url_prefix="/api")


def _note_rating_change():
    """Counts book-rating changes made since the model was last (re)built; shown to the admin.
    Personal recommendations react immediately (ratings are read per request); the SVD is retrained on rebuild."""
    g.db.execute("INSERT INTO app_settings(key, value) VALUES ('user_ratings_pending', '1') "
                 "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1")


def _payload():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _book_or_404(book_id):
    try:
        book_id = int(book_id)
    except (TypeError, ValueError):
        return None, (jsonify(ok=False, error=t("معرّف الكتاب غير صالح.")), 400)
    if not g.db.execute("SELECT 1 FROM books WHERE id=?", (book_id,)).fetchone():
        return None, (jsonify(ok=False, error=t("الكتاب غير موجود.")), 404)
    return book_id, None


@bp.route("/rate", methods=["POST"])
@login_required
def rate():
    data = _payload()
    book_id, err = _book_or_404(data.get("book_id"))
    if err:
        return err
    rating = data.get("rating")
    if rating is None or rating == 0:  # clears the rating
        cur = g.db.execute("DELETE FROM ratings WHERE user_id=? AND book_id=?", (g.user["id"], book_id))
        if cur.rowcount:
            _note_rating_change()
        g.db.commit()
        return jsonify(ok=True, rating=None)
    if isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5:
        return jsonify(ok=False, error=t("التقييم يجب أن يكون رقمًا من ١ إلى ٥.")), 400
    g.db.execute(
        "INSERT INTO ratings(user_id, book_id, rating) VALUES (?,?,?) "
        "ON CONFLICT(user_id, book_id) DO UPDATE SET rating=excluded.rating, updated_at=datetime('now')",
        (g.user["id"], book_id, rating))
    _note_rating_change()
    g.db.commit()
    return jsonify(ok=True, rating=rating)


@bp.route("/favorite", methods=["POST"])
@login_required
def favorite():
    data = _payload()
    book_id, err = _book_or_404(data.get("book_id"))
    if err:
        return err
    on = data.get("on")
    if not isinstance(on, bool):
        return jsonify(ok=False, error=t("قيمة غير صالحة.")), 400
    if on:
        g.db.execute("INSERT OR IGNORE INTO favorites(user_id, book_id) VALUES (?,?)", (g.user["id"], book_id))
    else:
        g.db.execute("DELETE FROM favorites WHERE user_id=? AND book_id=?", (g.user["id"], book_id))
    g.db.commit()
    return jsonify(ok=True, favorite=on)


@bp.route("/hide", methods=["POST"])
@login_required
def hide():
    """«لا يهمني هذا الكتاب»: the user id always comes from the session, never from the body."""
    data = _payload()
    raw = data.get("book_id")
    if isinstance(raw, bool) or not isinstance(raw, int):
        return jsonify(ok=False, error=t("معرّف الكتاب غير صالح.")), 400
    book_id, err = _book_or_404(raw)
    if err:
        return err
    on = data.get("on")
    if not isinstance(on, bool):
        return jsonify(ok=False, error=t("قيمة غير صالحة.")), 400
    if on:
        if not users_svc.hide_book(g.db, g.user["id"], book_id):
            return jsonify(ok=False, error=t("بلغت الحد الأقصى للكتب المخفية ({n}). ألغِ إخفاء بعضها أولًا.", n=users_svc.MAX_HIDDEN)), 400
    else:
        users_svc.unhide_book(g.db, g.user["id"], book_id)
    return jsonify(ok=True, hidden=on)


@bp.route("/status", methods=["POST"])
@login_required
def status():
    data = _payload()
    book_id, err = _book_or_404(data.get("book_id"))
    if err:
        return err
    value = data.get("status")
    if value is None:
        g.db.execute("DELETE FROM reading_history WHERE user_id=? AND book_id=?", (g.user["id"], book_id))
    elif value in ("want", "reading", "read"):
        g.db.execute(
            "INSERT INTO reading_history(user_id, book_id, status, finished_at) "
            "VALUES (?,?,?, CASE WHEN ?='read' THEN datetime('now') END) "
            "ON CONFLICT(user_id, book_id) DO UPDATE SET status=excluded.status, "
            "finished_at=CASE WHEN excluded.status='read' THEN COALESCE(reading_history.finished_at, datetime('now')) END, "
            "updated_at=datetime('now')",
            (g.user["id"], book_id, value, value))
    else:
        return jsonify(ok=False, error=t("حالة غير صالحة.")), 400
    g.db.commit()
    row = g.db.execute("SELECT rating FROM ratings WHERE user_id=? AND book_id=?", (g.user["id"], book_id)).fetchone()
    rating = row["rating"] if row else None
    title = g.db.execute("SELECT title FROM books WHERE id=?", (book_id,)).fetchone()["title"]
    # `needs_rating` lets the page offer the 1-5 star prompt (the user may answer "later")
    return jsonify(ok=True, status=value, rating=rating, title=title, needs_rating=(value == "read" and rating is None))


@bp.route("/search")
def search():
    q = (request.args.get("q") or "").strip()[:100]
    if not q:
        return jsonify(ok=True, results=[], total=0)
    res = books_svc.search_books(g.db, q, None, 1, None)
    return jsonify(ok=True, total=res["total"], results=[
        {"id": c["id"], "title": c["title"], "authors": c["authors"], "rating": c["average_rating"]}
        for c in res["cards"][:8]])


@bp.route("/recommendations")
def recommendations():
    from ..services.models import ModelUnavailable
    try:
        cards, result, ctx, params, _ = recommend_for_request(request.args, g.user["id"] if g.user else None)
    except ModelUnavailable:
        return jsonify(ok=False, error=t("لا توجد بيانات بعد.")), 503
    return jsonify(ok=True, notes=result.notes, used=result.used, params=params, results=[
        {"id": c["id"], "title": c["title"], "authors": c["authors"], "score": round(c["score"], 4),
         "reasons": c["reasons"], "components": c["components"]} for c in cards])


# ---- website satisfaction (separate from book ratings) ------------------------------------------
_site_throttle = LoginThrottle()


def _site_identity():
    """Signed-in user -> user_id. Guest -> hashed random key kept in the signed session cookie
    (no IP / fingerprint is stored). Returns (user_id, guest_key, token_was_created)."""
    if g.user is not None:
        return g.user["id"], None, False
    token = session.get("fb_guest")
    created = False
    if not (isinstance(token, str) and 16 <= len(token) <= 64):
        token, created = secrets.token_urlsafe(24), True
    return None, feedback_svc.guest_hash(token, current_app.config["SECRET_KEY"]), (token if created else None)


@bp.route("/site-rating", methods=["GET"])
def site_rating_get():
    """The visitor's OWN current rating only (never anyone else's)."""
    token = session.get("fb_guest")
    if g.user is not None:
        own = feedback_svc.get_own(g.db, user_id=g.user["id"])
    elif isinstance(token, str):
        own = feedback_svc.get_own(g.db, guest_key=feedback_svc.guest_hash(token, current_app.config["SECRET_KEY"]))
    else:
        own = None
    return jsonify(ok=True, rating=own["rating"] if own else None, comment=own["comment"] if own else "")


@bp.route("/site-rating", methods=["POST"])
def site_rating_post():
    data = _payload()
    key = hashlib.sha256(f"site|{request.remote_addr or '?'}".encode()).hexdigest()
    limit = int(current_app.config.get("SITE_RATING_MAX_PER_HOUR", 20))
    if _site_throttle.locked(key, limit, 3600):
        return jsonify(ok=False, error=t("أرسلت تقييمات كثيرة خلال وقت قصير. حاول لاحقًا.")), 429
    try:
        rating, comment = feedback_svc.validate(data.get("rating"), data.get("comment"))
    except feedback_svc.FeedbackError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    _site_throttle.fail(key, 3600)  # counts attempts that passed validation
    user_id, guest_key, new_token = _site_identity()
    updated = feedback_svc.save(g.db, rating, comment, user_id=user_id, guest_key=guest_key)
    if new_token:
        session["fb_guest"] = new_token
        session.permanent = True  # keep the guest key for the default cookie lifetime so "one rating" survives restarts of the browser
    return jsonify(ok=True, rating=rating, updated=updated)
