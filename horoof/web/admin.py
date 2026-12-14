"""Admin dashboard: statistics, book CRUD, goal keywords/mappings, users, model refresh, evaluation."""
from __future__ import annotations

import json
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for

from .. import db
from ..ml.evaluate import run_evaluation, save_evaluation
from ..ml.genres import clean_tag, infer_reading_level
from ..ml.textutil import normalize_text
from ..services import books as books_svc
from ..services import covers as covers_svc
from ..services import datamode
from ..services import feedback as feedback_svc
from ..services import users as users_svc
from ..services.ingest import compute_goal_mappings
from .common import admin_required
from ..i18n import localized, t

bp = Blueprint("admin", __name__, url_prefix="/admin")


def _stale():
    db.set_setting(g.db, "model_stale", "1")


@bp.route("/")
@admin_required
def dashboard():
    counts = books_svc.site_counts(g.db)
    last_run = g.db.execute("SELECT * FROM model_runs ORDER BY id DESC LIMIT 1").fetchone()
    evaluation = _read_evaluation()
    top_rated = [dict(r) for r in g.db.execute(
        "SELECT b.id, b.title, COUNT(*) n, AVG(r.rating) a FROM ratings r JOIN books b ON b.id=r.book_id "
        "GROUP BY b.id ORDER BY n DESC, a DESC LIMIT 5")]
    goal_counts = [dict(r, name=localized(r["name_ar"], r["name_en"])) for r in g.db.execute(
        "SELECT g.name_ar, g.name_en, COUNT(m.book_id) n FROM reading_goals g LEFT JOIN book_goal_mappings m "
        "ON m.goal_id=g.id AND m.score>=0.25 GROUP BY g.id ORDER BY g.id")]
    pending = int(db.get_setting(g.db, "user_ratings_pending", "0") or 0)
    diag = datamode.diagnostics(g.db, current_app.config, current_app.extensions["models"].info())
    cover_stats = covers_svc.summary(g.db)
    return render_template("admin/dashboard.html", counts=counts, pending_ratings=pending, diag=diag, cover_stats=cover_stats, last_run=last_run, top_rated=top_rated,
                           goal_counts=goal_counts, stale=db.get_setting(g.db, "model_stale") == "1",
                           model_info=current_app.extensions["models"].info(), evaluation=evaluation,
                           ingest=json.loads(db.get_setting(g.db, "ingest_report", "{}") or "{}"))


# ---- website satisfaction analytics (admin only; read-only) ---------------------------------------
@bp.route("/feedback")
@admin_required
def feedback():
    key, start, end, error = feedback_svc.parse_range(request.args)
    try:
        page = int(request.args.get("page", "1"))
    except ValueError:
        page = 1
    return render_template(
        "admin/feedback.html", range_key=key, ranges={k: t(v) for k, v in feedback_svc.RANGES.items()}, range_error=error,
        date_from=(request.args.get("from") or "")[:10] if key == "custom" else "",
        date_to=(request.args.get("to") or "")[:10] if key == "custom" else "",
        stats=feedback_svc.summary(g.db, start, end), recent=feedback_svc.recent(g.db, start, end, page))


# ---- books --------------------------------------------------------------------------------
@bp.route("/books")
@admin_required
def books():
    q = (request.args.get("q") or "").strip()[:100]
    try:
        page = int(request.args.get("page", "1"))
    except ValueError:
        page = 1
    res = books_svc.search_books(g.db, q, None, page, None) if q else None
    if res is None:
        total = g.db.execute("SELECT COUNT(*) FROM books").fetchone()[0]
        ids = [r["id"] for r in g.db.execute("SELECT id FROM books ORDER BY id DESC LIMIT ? OFFSET ?",
                                              (books_svc.PAGE_SIZE, (max(page, 1) - 1) * books_svc.PAGE_SIZE))]
        res = {"cards": books_svc.cards_for(g.db, ids, None), "total": total, "page": max(page, 1),
               "pages": max(1, -(-total // books_svc.PAGE_SIZE))}
    return render_template("admin/books.html", res=res, q=q)


def _book_form(book_id=None):
    goals, genres = books_svc.goals_and_genres(g.db)
    book = g.db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone() if book_id else None
    if book_id and not book:
        abort(404)
    selected = {r["slug"] for r in g.db.execute(
        "SELECT g.slug FROM book_genres bg JOIN genres g ON g.id=bg.genre_id WHERE bg.book_id=?", (book_id,))} if book_id else set()
    tags = ", ".join(r["tag"] for r in g.db.execute(
        "SELECT tag FROM book_tags WHERE book_id=? ORDER BY count DESC", (book_id,))) if book_id else ""
    mappings = {}
    if book_id:
        for r in g.db.execute("SELECT g.slug, m.score, m.source FROM book_goal_mappings m JOIN reading_goals g "
                              "ON g.id=m.goal_id WHERE m.book_id=?", (book_id,)):
            mappings[r["slug"]] = dict(r)
    return dict(book=book, goals=goals, genres=genres, selected=selected, tags=tags, mappings=mappings, errors={})


@bp.route("/books/new", methods=["GET", "POST"])
@bp.route("/books/<int:book_id>", methods=["GET", "POST"])
@admin_required
def book_edit(book_id=None):
    ctx = _book_form(book_id)
    if request.method == "POST":
        f = request.form
        title = " ".join((f.get("title") or "").split())
        errors = {}
        if not 1 <= len(title) <= 300:
            errors["title"] = t("العنوان مطلوب (حتى ٣٠٠ حرف).")
        year = None
        if f.get("year", "").strip():
            try:
                year = int(f["year"])
                if not -3000 <= year <= 2100:
                    raise ValueError
            except ValueError:
                errors["year"] = t("سنة غير صالحة.")
        level = "intermediate"
        manual = {}
        for slug in (x["slug"] for x in ctx["goals"]):
            raw = (f.get(f"goal_{slug}") or "").strip()
            if raw:
                try:
                    val = float(raw)
                    if not 0 <= val <= 1:
                        raise ValueError
                    manual[slug] = val
                except ValueError:
                    errors[f"goal_{slug}"] = t("رقم بين ٠ و١.")
        if errors:
            ctx["errors"] = errors
            ctx["form"] = f
            return render_template("admin/book_form.html", **ctx), 400
        authors = " ".join((f.get("authors") or "").split())[:300]
        desc = (f.get("description") or "").strip()[:5000]
        lang = (f.get("language_code") or "").strip()[:8]
        tags = [t for t in dict.fromkeys(clean_tag(x) for x in (f.get("tags") or "").split(",")) if t][:30]
        genre_slugs = [s for s in f.getlist("genres") if s in {x["slug"] for x in ctx["genres"]}]
        search = normalize_text(" ".join([title, authors, " ".join(t.replace("-", " ") for t in tags)]))
        with g.db:
            if book_id is None:
                book_id = (g.db.execute("SELECT COALESCE(MAX(id),0)+1 FROM books").fetchone()[0])
                g.db.execute(
                    "INSERT INTO books(id, title, authors, description, language_code, original_publication_year, "
                    "reading_level, reading_level_source, source, search_text) VALUES (?,?,?,?,?,?,?,'manual','admin',?)",
                    (book_id, title, authors, desc, lang, year, level, search))
            else:
                g.db.execute(
                    "UPDATE books SET title=?, authors=?, description=?, language_code=?, original_publication_year=?, "
                    "reading_level=?, reading_level_source='manual', search_text=? WHERE id=?",
                    (title, authors, desc, lang, year, level, search, book_id))
            g.db.execute("DELETE FROM book_tags WHERE book_id=?", (book_id,))
            g.db.executemany("INSERT INTO book_tags(book_id, tag, count) VALUES (?,?,1)", [(book_id, t) for t in tags])
            g.db.execute("DELETE FROM book_genres WHERE book_id=?", (book_id,))
            g.db.executemany(
                "INSERT INTO book_genres(book_id, genre_id) SELECT ?, id FROM genres WHERE slug=?",
                [(book_id, s) for s in genre_slugs])
        compute_goal_mappings(g.db, [book_id])  # auto rows refreshed; manual ones are never touched
        gid = {x["slug"]: x for x in g.db.execute("SELECT id, slug FROM reading_goals")}
        with g.db:
            for slug, row in gid.items():
                val = manual.get(slug)
                if val is None:
                    g.db.execute("DELETE FROM book_goal_mappings WHERE book_id=? AND goal_id=? AND source='manual'",
                                 (book_id, row["id"]))
                else:
                    g.db.execute("INSERT OR REPLACE INTO book_goal_mappings(book_id, goal_id, score, source, evidence) "
                                 "VALUES (?,?,?,'manual','[\"manual\"]')", (book_id, row["id"], val))
        compute_goal_mappings(g.db, [book_id])
        _stale()
        flash(t("تم حفظ الكتاب. سيُحدَّث نموذج التوصية تلقائيًا عند أول طلب."), "success")
        return redirect(url_for("admin.book_edit", book_id=book_id))
    if ctx["book"]:
        form = dict(ctx["book"], year=ctx["book"]["original_publication_year"], tags=ctx["tags"])
        for slug, m in ctx["mappings"].items():
            if m["source"] == "manual":
                form[f"goal_{slug}"] = m["score"]
    else:
        form = {"reading_level": "intermediate", "language_code": "ara", "tags": ""}
    ctx["form"] = form
    return render_template("admin/book_form.html", **ctx)


@bp.route("/books/<int:book_id>/delete", methods=["POST"])
@admin_required
def book_delete(book_id):
    cur = g.db.execute("DELETE FROM books WHERE id=?", (book_id,))
    g.db.commit()
    if cur.rowcount:
        _stale()
        flash(t("تم حذف الكتاب."), "info")
    return redirect(url_for("admin.books"))


# ---- goals ----------------------------------------------------------------------------------
def _split_list(text: str) -> list[str]:
    parts = [p.strip() for chunk in (text or "").splitlines() for p in chunk.split(",")]
    return [p for p in dict.fromkeys(parts) if p][:80]


@bp.route("/goals", methods=["GET", "POST"])
@admin_required
def goals():
    if request.method == "POST":
        row = g.db.execute("SELECT id FROM reading_goals WHERE slug=?", (request.form.get("slug"),)).fetchone()
        if not row:
            abort(404)
        keywords = _split_list(request.form.get("keywords", ""))
        hints = [clean_tag(h) for h in _split_list(request.form.get("tag_hints", ""))]
        hints = [h for h in hints if h]
        g.db.execute("UPDATE reading_goals SET keywords=?, tag_hints=? WHERE id=?",
                     (json.dumps(keywords, ensure_ascii=False), json.dumps(hints, ensure_ascii=False), row["id"]))
        g.db.commit()
        n = compute_goal_mappings(g.db)
        _stale()
        flash(t("تم حفظ كلمات الهدف وإعادة حساب الربط ({n} علاقة تلقائية).", n=n), "success")
        return redirect(url_for("admin.goals"))
    rows = []
    for r in g.db.execute("SELECT * FROM reading_goals ORDER BY id"):
        d = dict(r)
        d["name"] = localized(d["name_ar"], d["name_en"])
        d["keywords_text"] = "\n".join(json.loads(d["keywords"]))
        d["hints_text"] = "\n".join(json.loads(d["tag_hints"]))
        d["mapped"] = g.db.execute("SELECT COUNT(*) FROM book_goal_mappings WHERE goal_id=? AND score>=0.25", (d["id"],)).fetchone()[0]
        rows.append(d)
    return render_template("admin/goals.html", goals=rows)


# ---- users ----------------------------------------------------------------------------------
@bp.route("/users")
@admin_required
def users():
    rows = g.db.execute(
        "SELECT u.id, u.username, u.email, u.display_name, u.is_admin, u.created_at, u.last_login_at, "
        "(SELECT COUNT(*) FROM ratings r WHERE r.user_id=u.id) ratings, "
        "(SELECT COUNT(*) FROM favorites f WHERE f.user_id=u.id) favorites, "
        "(SELECT COUNT(*) FROM reading_history h WHERE h.user_id=u.id AND h.status='read') reads "
        "FROM users u ORDER BY u.id").fetchall()
    return render_template("admin/users.html", users=rows)


@bp.route("/users/<int:user_id>/admin", methods=["POST"])
@admin_required
def toggle_admin(user_id):
    if user_id == g.user["id"]:
        flash(t("لا يمكنك تغيير صلاحياتك بنفسك."), "error")
    else:
        g.db.execute("UPDATE users SET is_admin = 1 - is_admin WHERE id=?", (user_id,))
        g.db.commit()
        flash(t("تم تغيير الصلاحية."), "success")
    return redirect(url_for("admin.users"))


# ---- model & evaluation ---------------------------------------------------------------------
def _eval_path() -> Path:
    return Path(current_app.config["ARTIFACT_DIR"]) / "evaluation.json"


def _read_evaluation():
    path = _eval_path()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@bp.route("/model/rebuild", methods=["POST"])
@admin_required
def model_rebuild():
    try:
        bundle = current_app.extensions["models"].rebuild(g.db)
        flash(t("أُعيد بناء النموذج: {books} كتابًا و{ratings} تقييمًا.", books=len(bundle), ratings=bundle.meta['n_training_ratings']), "success")
    except Exception as exc:  # surfaced to the admin, logged with traceback
        current_app.logger.exception("model rebuild failed")
        flash(t("فشل بناء النموذج: {exc}", exc=exc), "error")
    return redirect(url_for("admin.dashboard"))


@bp.route("/evaluation", methods=["GET", "POST"])
@admin_required
def evaluation():
    if request.method == "POST":
        try:
            results = run_evaluation(g.db, current_app.config, ks=(5, 10), max_eval_users=1000)
            save_evaluation(g.db, results, current_app.config["ARTIFACT_DIR"])
            flash(t("اكتمل التقييم."), "success")
        except Exception as exc:
            current_app.logger.exception("evaluation failed")
            flash(t("تعذّر التقييم: {exc}", exc=exc), "error")
        return redirect(url_for("admin.evaluation"))
    return render_template("admin/evaluation.html", ev=_read_evaluation())
