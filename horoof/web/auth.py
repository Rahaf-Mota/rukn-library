"""Registration, login, logout."""
from __future__ import annotations

import sqlite3

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, session, url_for

from ..services import mailer, recovery
from ..services import users as users_svc
from . import language
from .common import client_key, safe_next, throttle, throttle_key
from ..i18n import N_, t

bp = Blueprint("auth", __name__)


def _start_session(user_id: int):
    """Fresh session (new csrf token, no fixation). `pwv` ties the session to the current password so that
    changing the password ends every other session."""
    session.clear()
    session["uid"] = user_id
    session["pwv"] = users_svc.password_version(g.db, user_id)
    session.permanent = False


def _next_target() -> str | None:
    return request.args.get("next") or request.form.get("next") or None


@bp.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(safe_next(_next_target(), default=url_for("pages.profile")))
    errors, values = {}, {}
    if request.method == "POST":
        values, errors = users_svc.validate_registration(request.form)
        if not errors:
            try:
                uid = users_svc.create_user(g.db, values["username"], values["email"], values["display_name"],
                                            values["password"])
            except sqlite3.IntegrityError:
                taken = g.db.execute("SELECT 1 FROM users WHERE username = ?", (values["username"],)).fetchone()
                errors["username" if taken else "email"] = (t("اسم المستخدم محجوز.") if taken
                                                              else t("هذا البريد مسجّل بالفعل."))
            else:
                _start_session(uid)
                g.db.execute("UPDATE users SET last_login_at=datetime('now') WHERE id=?", (uid,))
                g.db.commit()
                flash(t("أهلًا بك في رُكن! أخبرنا الآن بما تحب قراءته."), "success")
                target = _next_target()
                return language.after_login(g.db, redirect(url_for("pages.goals", next=safe_next(target)) if target and safe_next(target) != url_for("pages.home")
                                                            else url_for("pages.goals")), uid)
        values.pop("password", None)
    return render_template("auth/register.html", errors=errors, values=values), (400 if errors else 200)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(safe_next(_next_target(), default=url_for("pages.profile")))
    error, ident = None, ""
    if request.method == "POST":
        ident = (request.form.get("identifier") or "").strip()
        cfg = current_app.config
        key = throttle_key(ident)
        wait = throttle.locked(key, cfg["LOGIN_MAX_FAILURES"], cfg["LOGIN_LOCK_SECONDS"])
        if wait:
            error = t("محاولات كثيرة فاشلة. انتظر {wait} ثانية ثم حاول مجددًا.", wait=wait)
            return render_template("auth/login.html", error=error, ident=ident), 429
        user = users_svc.find_for_login(g.db, ident)
        if users_svc.verify_password(user, request.form.get("password", "")):
            throttle.reset(key)
            _start_session(user["id"])
            g.db.execute("UPDATE users SET last_login_at=datetime('now') WHERE id=?", (user["id"],))
            g.db.commit()
            return language.after_login(g.db, redirect(safe_next(request.args.get("next") or request.form.get("next"))), user["id"])
        throttle.fail(key, cfg["LOGIN_LOCK_SECONDS"])
        error = t("اسم المستخدم أو كلمة المرور غير صحيحة.")  # same message either way: no account enumeration
        return render_template("auth/login.html", error=error, ident=ident), 401
    return render_template("auth/login.html", error=error, ident=ident)


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash(t("تم تسجيل الخروج."), "info")
    return redirect(url_for("pages.home"))


# -- password recovery ----------------------------------------------------------------------------
SENT_MESSAGE = N_("إذا كان هذا البريد مسجّلًا لدينا فقد أُرسل إليه رابط استعادة صالح لمدة ٣٠ دقيقة. تحقق من صندوق الوارد.")
INVALID_LINK = N_("رابط الاستعادة غير صالح أو منتهي الصلاحية. اطلب رابطًا جديدًا.")


def _recovery_available() -> bool:
    cfg = current_app.config
    return mailer.is_configured(cfg) and bool(_base_url())


def _base_url() -> str:
    """Links are built from configuration, never from the request's Host header (host-header poisoning), except for the
    development-only outbox backend."""
    cfg = current_app.config
    if cfg.get("PUBLIC_BASE_URL"):
        return cfg["PUBLIC_BASE_URL"].rstrip("/")
    return request.url_root.rstrip("/") if mailer.backend_name(cfg) == "outbox" else ""


@bp.route("/forgot", methods=["GET", "POST"])
def forgot():
    if g.user:
        return redirect(url_for("pages.profile"))
    cfg = current_app.config
    if not _recovery_available():
        return render_template("auth/forgot.html", unavailable=True, message=None, error=None), 503
    if request.method == "GET":
        return render_template("auth/forgot.html", unavailable=False, message=None, error=None)
    th = common_throttles()
    ip_key = client_key()
    wait = th["request"].locked(ip_key, cfg["RESET_REQUEST_MAX"], cfg["RESET_REQUEST_WINDOW"])
    if wait:
        return render_template("auth/forgot.html", unavailable=False, message=None,
                               error=t("طلبات كثيرة. انتظر {wait} ثانية ثم حاول مجددًا.", wait=wait)), 429
    th["request"].fail(ip_key, cfg["RESET_REQUEST_WINDOW"])          # every request counts, not only failures
    email = (request.form.get("email") or "").strip().lower()
    if not users_svc.EMAIL_RE.match(email):
        return render_template("auth/forgot.html", unavailable=False, message=None, error=t("أدخل بريدًا إلكترونيًا صالحًا.")), 400
    mail_key = client_key("mail:" + email)
    limited = th["email"].locked(mail_key, cfg["RESET_EMAIL_MAX"], cfg["RESET_EMAIL_WINDOW"])
    if not limited:
        th["email"].fail(mail_key, cfg["RESET_EMAIL_WINDOW"])
        user = g.db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if user:
            token = recovery.issue(g.db, user["id"], cfg["RESET_TOKEN_SECONDS"])
            link = f"{_base_url()}{url_for('auth.reset_link', token=token)}"
            body = t("طلبتَ استعادة كلمة المرور في رُكن.\nافتح الرابط التالي خلال ٣٠ دقيقة (يعمل مرة واحدة):\n{link}\n\nإن لم تطلب ذلك فتجاهل الرسالة، ولن يتغير شيء.", link=link)
            try:
                mailer.send(cfg, email, t("استعادة كلمة المرور | رُكن"), body)
            except Exception:
                current_app.logger.error("password recovery mail could not be delivered")   # no address, no token
    # identical response whether the mailbox is registered, unknown, or rate-limited
    return render_template("auth/forgot.html", unavailable=False, message=t(SENT_MESSAGE), error=None)


def common_throttles():
    from .common import reset_throttles
    return reset_throttles()


def _invalid(code=400):
    return render_template("auth/reset.html", valid=False, error=t(INVALID_LINK), errors={}), code


def _token_blocked():
    cfg = current_app.config
    return common_throttles()["token"].locked(client_key(), cfg["RESET_TOKEN_MAX_FAILURES"], cfg["RESET_TOKEN_WINDOW"])


def _token_failed():
    common_throttles()["token"].fail(client_key(), current_app.config["RESET_TOKEN_WINDOW"])


@bp.route("/reset/<token>")
def reset_link(token):
    """The emailed link. The token is moved into the session and removed from the address bar."""
    if _token_blocked():
        return render_template("auth/reset.html", valid=False, error=t("محاولات كثيرة. حاول لاحقًا."), errors={}), 429
    if recovery.lookup(g.db, token) is None:
        _token_failed()
        return _invalid()
    session["reset_token"] = token
    return redirect(url_for("auth.reset_form"))


@bp.route("/reset", methods=["GET", "POST"])
def reset_form():
    if _token_blocked():
        return render_template("auth/reset.html", valid=False, error=t("محاولات كثيرة. حاول لاحقًا."), errors={}), 429
    token = session.get("reset_token")
    user = recovery.lookup(g.db, token) if token else None
    if user is None:
        session.pop("reset_token", None)
        _token_failed()
        return _invalid()
    if request.method == "GET":
        return render_template("auth/reset.html", valid=True, error=None, errors={})
    password = request.form.get("password") or ""
    errors = {}
    problems = users_svc.validate_password(password, user["username"])
    if problems:
        errors["password"] = " ".join(problems)
    if password != (request.form.get("password2") or ""):
        errors["password2"] = t("تأكيد كلمة المرور غير مطابق.")
    if errors:
        return render_template("auth/reset.html", valid=True, error=None, errors=errors), 400
    uid = recovery.consume(g.db, token, password)
    if uid is None:                                   # lost a race with another use or expired meanwhile
        session.pop("reset_token", None)
        _token_failed()
        return _invalid()
    session.clear()                                   # every session of this account (including this one) ends
    current_app.logger.info("password reset completed for user id %s", uid)
    flash(t("تم تغيير كلمة المرور. سجّل الدخول بكلمة المرور الجديدة."), "success")
    return redirect(url_for("auth.login"))
