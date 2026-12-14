"""Interface language: who decides, how the choice is remembered, and the switch endpoint.

Order of precedence: the signed-in user's saved choice (users.language) > the `horoof_lang` cookie > Arabic.
The Accept-Language header is deliberately NOT used: the site is Arabic-first and the switcher is always visible.
The cookie holds only the code "ar" or "en" (validated against a whitelist on every read), is HttpOnly, SameSite=Lax,
and Secure when the site runs over HTTPS."""
from __future__ import annotations

import json
import re
from pathlib import Path

from flask import Blueprint, abort, current_app, g, redirect, request, session, url_for

from .. import i18n
from .common import safe_next

bp = Blueprint("language", __name__)
COOKIE = "horoof_lang"
ONE_YEAR = 365 * 24 * 3600
_JS_CALL = re.compile(r'\bT\(("(?:[^"\\]|\\.)*")')
_js_cache: dict = {}


def cookie_language() -> str | None:
    value = request.cookies.get(COOKIE)
    return value if value in i18n.SUPPORTED else None


def choose(conn) -> str:
    uid = session.get("uid")
    if uid:
        row = conn.execute("SELECT language FROM users WHERE id = ?", (uid,)).fetchone()
        if row is not None and row["language"] in i18n.SUPPORTED:
            return row["language"]
    return cookie_language() or i18n.DEFAULT


def set_cookie(resp, lang: str):
    resp.set_cookie(COOKIE, lang, max_age=ONE_YEAR, httponly=True, samesite="Lax",
                    secure=bool(current_app.config.get("SESSION_COOKIE_SECURE")), path="/")
    return resp


def after_login(conn, resp, user_id: int):
    """A guest who picked a language keeps it when signing in (saved on the account if it has none yet); a user who
    already saved one gets it on this browser too."""
    row = conn.execute("SELECT language FROM users WHERE id = ?", (user_id,)).fetchone()
    saved = row["language"] if row is not None else None
    if saved in i18n.SUPPORTED:
        return set_cookie(resp, saved)
    chosen = cookie_language()
    if chosen:
        conn.execute("UPDATE users SET language = ? WHERE id = ?", (chosen, user_id))
        conn.commit()
    return resp


def js_messages(static_folder: str) -> dict:
    """The messages app.js asks for with T("..."), translated into the current language ({} for Arabic)."""
    if i18n.get_language() == "ar":
        return {}
    path = Path(static_folder) / "js" / "app.js"
    stamp = path.stat().st_mtime if path.exists() else 0
    if _js_cache.get("stamp") != stamp:
        ids = [json.loads(m) for m in _JS_CALL.findall(path.read_text(encoding="utf-8"))] if path.exists() else []
        _js_cache.update(stamp=stamp, ids=sorted(set(ids)))
    return {m: i18n.t(m) for m in _js_cache["ids"]}


@bp.route("/language", methods=["POST"])
def switch():
    lang = request.form.get("lang")
    if lang not in i18n.SUPPORTED:
        abort(400)
    resp = redirect(safe_next(request.form.get("next"), default=url_for("pages.home")))
    if g.user:
        g.db.execute("UPDATE users SET language = ? WHERE id = ?", (lang, g.user["id"]))
        g.db.commit()
    return set_cookie(resp, lang)


def init_app(app):
    @app.before_request
    def _language():
        g.lang = i18n.set_language(choose(g.db))

    @app.teardown_request
    def _reset_language(_exc):
        i18n.set_language(i18n.DEFAULT)

    app.jinja_env.globals["_"] = i18n.t

    @app.context_processor
    def _language_context():
        lang = i18n.get_language()
        other = "en" if lang == "ar" else "ar"
        return {"lang": lang, "text_dir": i18n.direction(lang), "other_lang": other,
                "other_lang_name": i18n.NATIVE_NAMES[other],
                "js_messages": js_messages(app.static_folder)}
