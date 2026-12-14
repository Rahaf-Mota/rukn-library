"""Public and user pages: home, goal selection, recommendations, book details, search, profile."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from datetime import datetime

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, session, url_for

from ..ml.hybrid import UserContext
from ..services import books as books_svc
from ..services import covers as covers_svc
from ..services import users as users_svc
from ..services.models import ModelUnavailable
from .common import login_required, safe_next
from ..i18n import N_, t

bp = Blueprint("pages", __name__)
log = logging.getLogger(__name__)
SORTS = {"relevance": N_("الأنسب لك"), "rating": N_("الأعلى تقييمًا"), "year": N_("الأحدث نشرًا")}
RESULT_COUNT = 24


def _models():
    return current_app.extensions["models"].get(g.db)


def recommend_for_request(args, user_id):
    """Shared by the results page and the API. Returns (cards, result, ctx, params)."""
    valid_goals = {r["slug"] for r in g.db.execute("SELECT slug FROM reading_goals")}
    valid_genres = {r["slug"] for r in g.db.execute("SELECT slug FROM genres")}
    explicit = "goals" in args or "genres" in args or args.get("mine") == "0"
    goals = [x for x in args.getlist("goals") if x in valid_goals][:3]
    genres = [x for x in args.getlist("genres") if x in valid_genres][:4]
    if explicit:
        ctx = users_svc.build_context(g.db, user_id, goals=goals, genres=genres, level=None)
    else:
        ctx = users_svc.build_context(g.db, user_id)
        ctx.level = None
    filters = {}
    if args.get("fgenre") in valid_genres:
        filters["genre"] = args["fgenre"]
    try:
        min_rating = float(args.get("min_rating", "") or 0)
        if 0 < min_rating <= 5:
            filters["min_rating"] = min_rating
    except ValueError:
        pass
    sort = args.get("sort") if args.get("sort") in SORTS else "relevance"
    bundle, recommender = _models()
    result = recommender.recommend(ctx, n=RESULT_COUNT, filters=filters)
    cards = books_svc.cards_for(g.db, [i.book_id for i in result.items], user_id)
    by_id = {i.book_id: i for i in result.items}
    for c in cards:
        item = by_id[c["id"]]
        c.update(score=item.score, reasons=item.reasons, components=item.components, anchor_id=item.anchor_book_id)
    if sort == "rating":
        cards.sort(key=lambda c: (c["average_rating"] or 0, c["ratings_count"]), reverse=True)
    elif sort == "year":
        cards.sort(key=lambda c: c["year"] or -9999, reverse=True)
    params = {"goals": ctx.goals, "genres": ctx.genres, "level": ctx.level, "sort": sort, **{
        "fgenre": filters.get("genre"), "flevel": filters.get("level"), "min_rating": filters.get("min_rating")}}
    return cards, result, ctx, params, bundle


@bp.route("/")
def home():
    goals, genres = books_svc.goals_and_genres(g.db)
    uid = g.user["id"] if g.user else None
    personal, popular, error = [], [], None
    try:
        bundle, rec = _models()
        if uid:
            ctx = users_svc.build_context(g.db, uid)
            if ctx.goals or ctx.ratings or ctx.favorites or ctx.genres:
                res = rec.recommend(ctx, n=6)
                cards = books_svc.cards_for(g.db, [i.book_id for i in res.items], uid)
                by_id = {i.book_id: i for i in res.items}
                for c in cards:
                    c["reasons"] = by_id[c["id"]].reasons
                personal = cards
    except ModelUnavailable:
        error = t("لا توجد كتب بعد. شغّل أمر الاستيراد (python manage.py setup).")
    popular = books_svc.cards_for(g.db, books_svc.popular_ids(g.db, 8), uid)
    return render_template("home.html", goals=goals, genres=genres, personal=personal, popular=popular,
                           counts=books_svc.site_counts(g.db), error=error)


@bp.route("/goals")
def goals():
    goals_, genres = books_svc.goals_and_genres(g.db)
    prefs = users_svc.get_preferences(g.db, g.user["id"]) if g.user else {"goals": [], "genres": [], "level": None}
    nxt = request.args.get("next")
    next_url = safe_next(nxt) if nxt and safe_next(nxt) != url_for("pages.home") else ""
    return render_template("goals.html", goals=goals_, genres=genres, prefs=prefs, levels=users_svc.LEVELS, next_url=next_url)


@bp.route("/preferences", methods=["POST"])
@login_required
def save_preferences():
    users_svc.save_preferences(g.db, g.user["id"], request.form.getlist("goals"), request.form.getlist("genres"),
                               request.form.get("level"))
    flash(t("تم حفظ تفضيلاتك."), "success")
    return redirect(safe_next(request.form.get("next") or request.args.get("next"), default=url_for("pages.recommendations")))


@bp.route("/recommendations")
def recommendations():
    uid = g.user["id"] if g.user else None
    goals_, genres = books_svc.goals_and_genres(g.db)
    try:
        cards, result, ctx, params, bundle = recommend_for_request(request.args, uid)
    except ModelUnavailable:
        return render_template("error.html", code=503, title=t("لا توجد بيانات بعد"),
                               text=t("لم تُستورد أي كتب. شغّل: python manage.py setup")), 503
    goal_names = {x["slug"]: x["name"] for x in goals_}
    return render_template("recommendations.html", cards=cards, result=result, params=params, goals=goals_,
                           genres=genres, sorts={k: t(v) for k, v in SORTS.items()}, goal_names=goal_names, levels=users_svc.LEVELS,
                           collab_used=result.used.get("collab"), notes=result.notes, query=request.args)


@bp.route("/books/<int:book_id>")
def book(book_id):
    uid = g.user["id"] if g.user else None
    card = books_svc.get_book(g.db, book_id, uid)
    if card is None:
        abort(404)
    related = []
    try:
        bundle, rec = _models()
        rel = rec.related(book_id, n=6, exclude=users_svc.hidden_ids(g.db, uid))
        cards = books_svc.cards_for(g.db, [r["book_id"] for r in rel], uid)
        by_id = {r["book_id"]: r for r in rel}
        for c in cards:
            c["reasons"] = by_id[c["id"]]["reasons"]
        related = cards
    except ModelUnavailable:
        pass
    return render_template("book.html", book=card, related=related)


@bp.route("/covers/<int:book_id>")
def cover(book_id):
    """The verified, cached cover of a book (fetched once by the server from an identifier-matched source),
    or 404 so the page keeps the Horoof placeholder. Never redirects to or proxies arbitrary URLs."""
    # Only the legacy COVER_MODE=server may fetch covers on the server. In the default hotlink mode (and in 'off') this route
    # never touches the network: Open Library says its Covers API is not meant for bulk download.
    found = covers_svc.resolve(g.db, current_app.config, book_id) if current_app.config.get("COVER_MODE") == "server" else None
    if found is None:
        resp = current_app.response_class(status=404)
        resp.headers["Cache-Control"] = "public, max-age=900"
        return resp
    path, mime = found
    resp = send_file(path, mimetype=mime, max_age=7 * 86400, conditional=True)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@bp.route("/alt-covers/<name>")
def alt_cover(name):
    """AI-generated alternative cover images (pre-made bucket pictures with recorded provenance); nothing is generated here."""
    from ..services import altcovers
    directory = current_app.config.get("ALT_COVER_DIR")
    if not directory or name not in altcovers.available(directory):
        abort(404)
    resp = send_file(Path(directory) / name, mimetype="image/webp", max_age=7 * 86400, conditional=True)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@bp.route("/search")
def search():
    q = (request.args.get("q") or "").strip()[:100]
    return redirect(url_for("khater.index", q=q or None))


# ---- profile --------------------------------------------------------------------------------
@bp.route("/profile")
@login_required
def profile():
    uid = g.user["id"]
    tab = request.args.get("tab", "favorites")
    if tab not in ("favorites", "read", "reading", "want", "rated", "history", "hidden", "settings"):
        tab = "favorites"
    goals_, genres = books_svc.goals_and_genres(g.db)
    prefs = users_svc.get_preferences(g.db, uid)
    stats = users_svc.profile_stats(g.db, uid)
    shelf = books_svc.user_shelf(g.db, uid, tab) if tab in ("favorites", "read", "reading", "want", "rated", "hidden") else []
    timeline = books_svc.reading_timeline(g.db, uid) if tab == "history" else []
    goal_names = {x["slug"]: x["name"] for x in goals_}
    genre_names = {x["slug"]: x["name"] for x in genres}
    return render_template("profile.html", tab=tab, stats=stats, prefs=prefs, shelf=shelf, timeline=timeline,
                           goal_names=goal_names, genre_names=genre_names, goals=goals_, genres=genres,
                           levels=users_svc.LEVELS, colors=users_svc.AVATAR_COLORS, errors={}, form=dict(g.user))


@bp.route("/profile/edit", methods=["POST"])
@login_required
def profile_edit():
    errors = users_svc.update_profile(g.db, g.user["id"], request.form)
    if errors:
        goals_, genres = books_svc.goals_and_genres(g.db)
        uid = g.user["id"]
        return render_template(
            "profile.html", tab="settings", stats=users_svc.profile_stats(g.db, uid),
            prefs=users_svc.get_preferences(g.db, uid), shelf=[], timeline=[],
            goal_names={x["slug"]: x["name"] for x in goals_}, genre_names={x["slug"]: x["name"] for x in genres},
            goals=goals_, genres=genres, levels=users_svc.LEVELS, colors=users_svc.AVATAR_COLORS,
            errors=errors, form=request.form), 400
    flash(t("تم تحديث ملفك الشخصي."), "success")
    return redirect(url_for("pages.profile", tab="settings"))


@bp.route("/profile/password", methods=["POST"])
@login_required
def change_password():
    current, new = request.form.get("current_password", ""), request.form.get("new_password", "")
    if not users_svc.verify_password(g.user, current):
        flash(t("كلمة المرور الحالية غير صحيحة."), "error")
    elif new != request.form.get("new_password2", ""):
        flash(t("تأكيد كلمة المرور الجديدة غير مطابق."), "error")
    else:
        problems = users_svc.validate_password(new, g.user["username"])
        if problems:
            flash(" ".join(problems), "error")
        else:
            from werkzeug.security import generate_password_hash
            g.db.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new), g.user["id"]))
            g.db.commit()
            from ..services import recovery
            recovery.revoke_all(g.db, g.user["id"])          # an emailed link from before this change must stop working
            session["pwv"] = users_svc.password_version(g.db, g.user["id"])      # this session stays signed in, all others end
            flash(t("تم تغيير كلمة المرور."), "success")
    return redirect(url_for("pages.profile", tab="settings"))


@bp.route("/profile/export.json")
@login_required
def profile_export():
    """The user's own data (GDPR-style export)."""
    uid = g.user["id"]
    rows = lambda sql: [dict(r) for r in g.db.execute(sql, (uid,))]
    data = {
        "profile": {k: g.user[k] for k in ("username", "email", "display_name", "bio", "city", "yearly_goal",
                                           "created_at", "last_login_at")},
        "preferences": users_svc.get_preferences(g.db, uid),
        "ratings": rows("SELECT book_id, rating, updated_at FROM ratings WHERE user_id=?"),
        "favorites": rows("SELECT book_id, created_at FROM favorites WHERE user_id=?"),
        "reading_history": rows("SELECT book_id, status, finished_at, updated_at FROM reading_history WHERE user_id=?"),
        "hidden_books": rows("SELECT book_id, created_at FROM hidden_books WHERE user_id=?"),
        "site_feedback": rows("SELECT rating, comment, created_at, updated_at FROM site_feedback WHERE user_id=?"),
        "exported_at": datetime.now().isoformat(timespec="seconds"),
    }
    resp = jsonify(data)
    resp.headers["Content-Disposition"] = "attachment; filename=horoof-my-data.json"
    return resp


@bp.route("/profile/delete", methods=["POST"])
@login_required
def delete_account():
    if not users_svc.verify_password(g.user, request.form.get("password", "")):
        flash(t("كلمة المرور غير صحيحة، لم يُحذف الحساب."), "error")
        return redirect(url_for("pages.profile", tab="settings"))
    g.db.execute("DELETE FROM users WHERE id=?", (g.user["id"],))
    g.db.commit()
    session.clear()
    flash(t("تم حذف حسابك وكل بياناتك."), "info")
    return redirect(url_for("pages.home"))


@bp.route("/about")
def about():
    from ..ml.bundle import BUNDLE_VERSION
    return render_template("about.html", bundle_version=BUNDLE_VERSION)
