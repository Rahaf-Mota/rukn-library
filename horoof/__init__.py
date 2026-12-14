"""حروف | Horoof - personalised Arabic-first book recommendation system."""
from __future__ import annotations

import logging
import sqlite3
from logging.handlers import RotatingFileHandler
from pathlib import Path

from flask import Flask, g, jsonify, render_template, request

from . import db
from .config import default_config, get_secret_key
from .services import datamode
from .services.models import ModelManager
from .i18n import N_, t

__version__ = "1.0.0"
log = logging.getLogger(__name__)


def create_app(overrides: dict | None = None) -> Flask:
    app = Flask(__name__)
    config = default_config()
    config.update(overrides or {})
    if overrides and "DATABASE" in overrides and "COVER_DIR" not in overrides:
        # an overridden database always gets its own cover folder (never the default instance/covers)
        config["COVER_DIR"] = str(Path(config["DATABASE"]).resolve().parent / (Path(config["DATABASE"]).stem + "_covers"))
    if overrides and "DATABASE" in overrides and "COVER_MANIFEST" not in overrides:
        config["COVER_MANIFEST"] = str(Path(config["DATABASE"]).resolve().parent / (Path(config["DATABASE"]).stem + "_cover_manifest.json"))
    app.config.update(config)
    app.config["SECRET_KEY"] = config.get("SECRET_KEY") or get_secret_key(config["INSTANCE_DIR"])
    app.json.ensure_ascii = False
    _setup_logging(app)

    proxies = int(app.config.get("TRUSTED_PROXIES") or 0)
    if proxies > 0:
        # Only the rightmost `proxies` X-Forwarded-For hops (added by our own proxies) are believed; the Host header and
        # path prefix are never taken from the proxy (recovery links use PUBLIC_BASE_URL, not the request).
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxies, x_proto=proxies, x_host=0, x_port=0, x_prefix=0)

    # schema is created on first start (idempotent)
    conn = db.connect(app.config["DATABASE"])
    try:
        db.migrate(conn)
        from .services.ingest import seed_reference_data
        seed_reference_data(conn)
    finally:
        conn.close()

    app.extensions["models"] = ModelManager(app.config)

    @app.before_request
    def _open_db():
        g.db = db.connect(app.config["DATABASE"])

    @app.teardown_request
    def _close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    from .web import language          # must run before the data-mode guard so even its error pages are translated
    language.init_app(app)

    @app.before_request
    def _data_mode_guard():
        """Never present the wrong data: a database that does not match HOROOF_DATA_MODE (or mixes synthetic and real
        books) gets a safe error page. Static files, login and the admin area stay reachable for diagnostics."""
        ep = request.endpoint or ""
        if ep == "static" or ep.startswith(("admin.", "auth.", "language.")):
            return None
        why = datamode.problem(g.db, app.config.get("DATA_MODE", "auto"))
        if why is None:
            return None
        log.warning("data mode guard (%s): %s", app.config.get("DATA_MODE"), why)
        if why == "no_books" and app.config.get("DATA_MODE", "auto") == "auto":
            return None  # an empty database keeps its existing friendly "no data yet" pages
        title, text = (t(m) for m in datamode.USER_MESSAGES.get(app.config.get("DATA_MODE"), (N_("البيانات غير متسقة"), N_("تعذّر عرض الكتب الآن. حاول لاحقًا."))))
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error=title), 503
        return render_template("error.html", code=503, title=title, text=text), 503

    from .web import common
    common.init_app(app)
    from .web import admin, api, auth, khater, pages
    for module in (pages, auth, api, admin, language, khater):
        app.register_blueprint(module.bp)
    _register_errors(app)
    return app


def _setup_logging(app: Flask) -> None:
    if app.config.get("TESTING"):
        return
    Path(app.config["LOG_DIR"]).mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(Path(app.config["LOG_DIR"]) / "horoof.log", maxBytes=1_000_000, backupCount=3,
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        root.addHandler(handler)


def _register_errors(app: Flask) -> None:
    messages = {
        400: (N_("طلب غير صالح"), N_("تعذّر فهم الطلب. تحقّق من البيانات وحاول مرة أخرى.")),
        403: (N_("غير مسموح"), N_("ليست لديك صلاحية للوصول إلى هذه الصفحة.")),
        404: (N_("الصفحة غير موجودة"), N_("لم نجد ما تبحث عنه. ربما تغيّر الرابط.")),
        405: (N_("طريقة غير مسموحة"), N_("هذا الطلب غير مدعوم لهذه الصفحة.")),
        413: (N_("الطلب كبير جدًا"), N_("حجم البيانات المرسلة أكبر من المسموح.")),
        500: (N_("حدث خطأ غير متوقع"), N_("نعتذر، حدث خطأ من جانبنا. جرّب مرة أخرى بعد قليل.")),
    }

    def handler(error):
        code = getattr(error, "code", 500) or 500
        if code == 500:
            app.logger.exception("unhandled error on %s", request.path)
        title, text = (t(m) for m in messages.get(code, messages[500]))
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error=text), code
        return render_template("error.html", code=code, title=title, text=text), code

    for code in messages:
        app.register_error_handler(code, handler)
    app.register_error_handler(sqlite3.DatabaseError, lambda e: handler(type("E", (), {"code": 500})()))
