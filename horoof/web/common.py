"""Cross-cutting web helpers: sessions, CSRF, security headers, rate limiting, template filters."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from functools import wraps
from urllib.parse import urlparse

from flask import abort, current_app, flash, g, jsonify, redirect, request, session, url_for

from ..i18n import digits as ar_digits          # Arabic-Indic digits on Arabic pages, plain digits on English ones
from ..services import users as users_svc
from ..i18n import t

CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
COVER_VARIANTS = 12

COVER_IMG_HOSTS = "https://covers.openlibrary.org https://*.mzstatic.com https://books.google.com https://i.ytimg.com"      # only the host the <img> URLs name; no other host is allowed
CSP_TEMPLATE = ("default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; img-src 'self' data:{img}; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'")
CSP = CSP_TEMPLATE.format(img="")


KHATER_IMG_HOSTS = " https://is1-ssl.mzstatic.com https://books.google.com"   # covers of the «ابحث بما يجول بخاطرك» page only


def csp_for(config, extra_img: str = "") -> str:
    """Images may come from the cover host only when covers are shown straight from it (COVER_MODE=hotlink).
    extra_img adds hosts for one page only (the semantic-search page shows Apple Books / Google Books covers)."""
    img = (" " + COVER_IMG_HOSTS) if config.get("COVER_MODE", "hotlink") == "hotlink" else ""
    return CSP_TEMPLATE.format(img=img + extra_img)


# ---- login throttling (in-memory; per process) --------------------------------------------------
class LoginThrottle:
    SWEEP_AT = 5000

    def __init__(self):
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def _prune(self, key, window):
        now = time.time()
        kept = [t for t in self._failures.get(key, []) if now - t < window]
        if kept:
            self._failures[key] = kept
        else:
            self._failures.pop(key, None)        # keys with no live failures are dropped: memory stays bounded

    def locked(self, key, max_failures, window) -> int:
        """Seconds still locked (0 = allowed)."""
        with self._lock:
            self._prune(key, window)
            hits = self._failures.get(key, [])
            if len(hits) >= max_failures:
                return int(window - (time.time() - hits[0])) + 1
            return 0

    def fail(self, key, window):
        with self._lock:
            self._prune(key, window)
            self._failures.setdefault(key, []).append(time.time())
            if len(self._failures) > self.SWEEP_AT:      # keys nobody touches again would otherwise live forever
                now = time.time()
                for k in [k for k, hits in self._failures.items() if not hits or now - hits[-1] >= window]:
                    del self._failures[k]

    def reset(self, key):
        with self._lock:
            self._failures.pop(key, None)


throttle = LoginThrottle()


def reset_throttles() -> dict:
    """Per-app throttles for password recovery (so separate apps/tests never share counters)."""
    store = current_app.extensions.setdefault("reset_throttles", {})
    for name in ("request", "email", "token"):
        store.setdefault(name, LoginThrottle())
    return store


def client_key(extra: str = "") -> str:
    return hashlib.sha256(f"{request.remote_addr or '?'}|{extra.lower()}".encode()).hexdigest()


def throttle_key(identifier: str) -> str:
    ip = request.remote_addr or "?"
    return hashlib.sha256(f"{ip}|{(identifier or '').lower()}".encode()).hexdigest()


# ---- CSRF -----------------------------------------------------------------------------------
def csrf_token() -> str:
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


def _check_csrf():
    if request.method in SAFE_METHODS or current_app.config.get("CSRF_DISABLED"):
        return
    sent = request.headers.get(CSRF_HEADER) or request.form.get("csrf_token") or ""
    expected = session.get("_csrf", "")
    if not expected or not hmac.compare_digest(sent, expected):
        if request.path.startswith("/api/"):
            abort(400)
        flash(t("انتهت صلاحية النموذج. أعد المحاولة."), "error")
        abort(400)


def safe_next(target: str | None, default: str | None = None) -> str:
    """Only same-site relative redirects (prevents open redirects); anything else gives `default` (the home page)."""
    fallback = default or url_for("pages.home")
    if not target:
        return fallback
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return fallback
    return target


# ---- auth decorators ------------------------------------------------------------------------
def login_required(view):
    @wraps(view)
    def wrapped(*a, **kw):
        if g.user is None:
            if request.path.startswith("/api/"):
                return jsonify(ok=False, error=t("سجّل الدخول أولًا.")), 401
            flash(t("سجّل الدخول للمتابعة."), "info")
            return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))
        return view(*a, **kw)
    return wrapped


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*a, **kw):
        if not g.user["is_admin"]:
            abort(403)
        return view(*a, **kw)
    return wrapped


# ---- cover design -------------------------------------------------------------------------
def cover_variant(book_id) -> int:
    return int(hashlib.md5(str(book_id).encode()).hexdigest()[:6], 16) % COVER_VARIANTS


def _stars(value):
    value = 0 if value is None else float(value)
    full = int(round(value))
    return "★" * full + "☆" * (5 - full)


def init_app(app):
    @app.before_request
    def _load_user():
        g.user = None
        uid = session.get("uid")
        if uid:
            g.user = users_svc.get_user(g.db, uid)
            if g.user is not None and session.get("pwv") != users_svc._marker(g.user["password_hash"]):
                g.user = None                       # password changed since this session started (or an old cookie)
                session.pop("uid", None); session.pop("pwv", None)
            if g.user is None:
                session.pop("uid", None)
        _check_csrf()

    @app.after_request
    def _headers(resp):
        resp.headers["Content-Security-Policy"] = csp_for(
            current_app.config, KHATER_IMG_HOSTS if request.endpoint == "khater.index" else "")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        cfg = current_app.config
        if cfg.get("SESSION_COOKIE_SECURE") and cfg.get("HSTS_SECONDS", 0) > 0 and request.is_secure:
            resp.headers["Strict-Transport-Security"] = f"max-age={int(cfg['HSTS_SECONDS'])}"   # no includeSubDomains/preload: opt-in decisions
        if request.endpoint and ("auth." in request.endpoint or "profile" in request.endpoint
                                 or request.path.startswith(("/api/", "/admin"))):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.context_processor
    def _inject():
        from .. import db
        kind = db.get_setting(g.db, "data_source_kind") if "db" in g else None
        label = db.get_setting(g.db, "data_source_label") if "db" in g else None
        return {"current_user": g.get("user"), "csrf_token": csrf_token, "data_kind": kind, "data_label": label}

    app.jinja_env.globals["csrf_token"] = csrf_token  # visible inside imported macros too
    app.jinja_env.filters["ar"] = ar_digits
    app.jinja_env.filters["cover"] = cover_variant
    app.jinja_env.filters["stars"] = _stars
    app.jinja_env.filters["initial"] = lambda s: (s or "؟").strip()[:1].upper()
    app.jinja_env.filters["pct"] = lambda v: ar_digits(f"{round(float(v) * 100)}{t('٪')}" if v is not None else "—")
    app.jinja_env.filters["num"] = lambda v, d=1: ar_digits(f"{float(v):.{d}f}") if v is not None else "—"
    app.jinja_env.filters["avatar_class"] = lambda c: f"av{users_svc.AVATAR_COLORS.index(c)}" if c in users_svc.AVATAR_COLORS else "av0"
    app.jinja_env.filters["level_ar"] = lambda s: {"beginner": t("مبتدئ"), "intermediate": t("متوسط"), "advanced": t("متقدم")}.get(s, "—")
    app.jinja_env.filters["status_ar"] = lambda s: {"want": t("أريد قراءته"), "reading": t("أقرؤه الآن"), "read": t("قرأته")}.get(s, "")
    app.jinja_env.filters["ts"] = lambda t: __import__("datetime").datetime.utcfromtimestamp(t).strftime("%Y-%m-%d %H:%M UTC")
    app.jinja_env.filters["dtfmt"] = lambda s: ar_digits((s or "")[:10])
