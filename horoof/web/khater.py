"""«ابحث بما يجول بخاطرك»: describe what you feel like reading, in your own words, and get matching books.

Uses its own book list (data/khater/books.csv + embeddings.npy), independent of the Horoof database.
"""
from __future__ import annotations

import logging
from pathlib import Path

from flask import Blueprint, current_app, render_template, request

from ..i18n import N_, t
from ..services import khater as khater_svc

bp = Blueprint("khater", __name__)
log = logging.getLogger(__name__)
RESULT_COUNT = 24

FORMAT_LABELS = {"audiobook": N_("سماعي"), "paper": N_("ورقي"), "ebook": N_("إلكتروني")}
# Class and language names are dataset vocabulary (Arabic is their key); listed here once so the catalog check sees them.
_CATALOG_NAMES = (
    N_("تنمية ذاتية"), N_("أعمال ومال"), N_("بوليسي وغموض"), N_("رعب وتشويق"), N_("تاريخ"), N_("خيال علمي وفانتازيا"),
    N_("رومانسي"), N_("علم نفس"), N_("دين وإسلاميات"), N_("فلسفة وفكر"), N_("سير وتراجم"), N_("أطفال وناشئة"),
    N_("أدب ساخر"), N_("شعر"), N_("سياسة"), N_("روايات وأدب عام"), N_("نقد أدبي ولغة"), N_("علوم وتعليم"),
    N_("سفر ورحلات"), N_("فنون وقصص مصورة"), N_("صحة وأسرة وعلاقات"), N_("رياضة وهوايات وطبخ"),
    N_("العربية"), N_("الإنجليزية"), N_("الفرنسية"), N_("الإسبانية"), N_("الإيطالية"), N_("الألمانية"),
    N_("الروسية"), N_("اليابانية"), N_("الكورية"), N_("الصينية"), N_("التركية"), N_("البرتغالية"))
EXAMPLES = (N_("رواية حب حزينة عن الغربة"), N_("أريد تنظيم وقتي والتخلص من التسويف"),
            N_("قصة غموض وجريمة في قرية صغيرة"), N_("كتب عن تاريخ الأندلس"))


def _engine():
    data_dir = current_app.config.get("KHATER_DIR") or Path(current_app.root_path).parent / "data" / "khater"
    return khater_svc.get_engine(data_dir)


@bp.route("/khater")
def index():
    q = (request.args.get("q") or "").strip()[:khater_svc.MAX_QUERY_CHARS]
    fmt, lang, category = (request.args.get(k) or "" for k in ("fmt", "lang", "category"))
    ctx = dict(q=q, fmt=fmt, lang=lang, category=category, results=None, unavailable=False, mode="keyword",
               examples=[t(e) for e in EXAMPLES])
    try:
        engine = _engine()
        engine.load()
    except khater_svc.DataUnavailable as exc:
        log.warning("khater data unavailable: %s", exc)
        ctx["unavailable"] = True
        return render_template("khater.html", **ctx)
    ctx.update(
        mode=engine.mode,
        formats=[(f, t(FORMAT_LABELS[f])) for f in engine.formats],
        languages=[(l, t(khater_svc.LANGUAGE_NAMES.get(l, l))) for l in engine.languages],
        categories=[(c, t(c)) for c in engine.class_names])
    if q:
        results = engine.search(q, fmt=fmt or None, lang=lang or None, category=category or None, top_k=RESULT_COUNT)
        for r in results:
            r["format_label"] = t(FORMAT_LABELS[r["format"]]) if r["format"] in FORMAT_LABELS else r["format"]
            r["language_label"] = t(khater_svc.LANGUAGE_NAMES.get(r["language"], r["language"]))
            r["category_labels"] = [t(c) for c in r["categories"]]
        ctx["results"] = results
    return render_template("khater.html", **ctx)
