"""User accounts: validation, creation, preferences, profile statistics, recommendation context."""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime

from werkzeug.security import check_password_hash, generate_password_hash

from ..ml.hybrid import UserContext
from ..i18n import t

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.]{3,32}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s.]{2,}$")
AVATAR_COLORS = ["#0B1F3F", "#1F8A78", "#C98A12", "#7A3E9D", "#B23A48", "#2F6DB5", "#4F772D", "#5B4B49"]
LEVELS = ("beginner", "intermediate", "advanced")
_DUMMY_HASH = generate_password_hash("horoof-dummy-password")


def validate_password(password: str, username: str = "") -> list[str]:
    errors = []
    if len(password) < 8:
        errors.append(t("كلمة المرور يجب ألا تقل عن ٨ أحرف."))
    if len(password) > 128:
        errors.append(t("كلمة المرور طويلة جدًا (الحد ١٢٨ حرفًا)."))
    if not re.search(r"[A-Za-z؀-ۿ]", password) or not re.search(r"\d", password):
        errors.append(t("كلمة المرور يجب أن تحتوي على حروف وأرقام."))
    if username and username.lower() in password.lower():
        errors.append(t("كلمة المرور لا يجب أن تتضمن اسم المستخدم."))
    return errors


def validate_registration(form) -> tuple[dict, dict]:
    """Returns (clean values, {field: message})."""
    username = (form.get("username") or "").strip()
    email = (form.get("email") or "").strip().lower()
    display = " ".join((form.get("display_name") or "").split())
    password = form.get("password") or ""
    errors: dict[str, str] = {}
    if not USERNAME_RE.match(username):
        errors["username"] = t("اسم المستخدم من ٣ إلى ٣٢ حرفًا إنجليزيًا أو أرقامًا أو (_ .) فقط.")
    if not EMAIL_RE.match(email):
        errors["email"] = t("البريد الإلكتروني غير صالح.")
    if not 1 <= len(display) <= 60:
        errors["display_name"] = t("الاسم الظاهر مطلوب (حتى ٦٠ حرفًا).")
    pw_errors = validate_password(password, username)
    if pw_errors:
        errors["password"] = " ".join(pw_errors)
    if password != (form.get("password2") or ""):
        errors["password2"] = t("تأكيد كلمة المرور غير مطابق.")
    return {"username": username, "email": email, "display_name": display, "password": password}, errors


def create_user(conn: sqlite3.Connection, username: str, email: str, display_name: str, password: str,
                is_admin: bool = False) -> int:
    """Raises sqlite3.IntegrityError on a duplicate username/email."""
    color = AVATAR_COLORS[sum(map(ord, username)) % len(AVATAR_COLORS)]
    cur = conn.execute(
        "INSERT INTO users(username, email, password_hash, display_name, avatar_color, is_admin) VALUES (?,?,?,?,?,?)",
        (username, email, generate_password_hash(password), display_name, color, int(is_admin)))
    conn.commit()
    return cur.lastrowid


def find_for_login(conn, identifier: str):
    identifier = (identifier or "").strip()
    return conn.execute("SELECT * FROM users WHERE username = ? OR email = ?", (identifier, identifier.lower())).fetchone()


def verify_password(user, password: str) -> bool:
    """Constant-ish time whether or not the user exists."""
    if user is None:
        check_password_hash(_DUMMY_HASH, password or "")
        return False
    return check_password_hash(user["password_hash"], password or "")


def password_version(conn, user_id: int) -> str:
    """Opaque marker of the user's current password (a keyed hash of the stored hash; the cookie never carries the hash)."""
    row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    return _marker(row["password_hash"]) if row else ""


def _marker(password_hash: str) -> str:
    import hashlib
    from flask import current_app
    return hashlib.sha256((current_app.config["SECRET_KEY"] + "|pwv|" + password_hash).encode()).hexdigest()[:24]


def get_user(conn, user_id: int):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def update_profile(conn, user_id: int, form) -> dict:
    """Validate + save editable profile fields. Returns {field: error}."""
    display = " ".join((form.get("display_name") or "").split())
    email = (form.get("email") or "").strip().lower()
    bio = (form.get("bio") or "").strip()
    city = " ".join((form.get("city") or "").split())
    color = form.get("avatar_color") or ""
    errors: dict[str, str] = {}
    if not 1 <= len(display) <= 60:
        errors["display_name"] = t("الاسم الظاهر مطلوب (حتى ٦٠ حرفًا).")
    if not EMAIL_RE.match(email):
        errors["email"] = t("البريد الإلكتروني غير صالح.")
    if len(bio) > 400:
        errors["bio"] = t("النبذة لا تتجاوز ٤٠٠ حرف.")
    if len(city) > 60:
        errors["city"] = t("المدينة لا تتجاوز ٦٠ حرفًا.")
    if color not in AVATAR_COLORS:
        errors["avatar_color"] = t("لون غير مسموح.")
    try:
        yearly = int(form.get("yearly_goal", "12"))
        if not 0 <= yearly <= 1000:
            raise ValueError
    except ValueError:
        errors["yearly_goal"] = t("هدف القراءة السنوي رقم بين ٠ و١٠٠٠.")
        yearly = 12
    if errors:
        return errors
    try:
        conn.execute("UPDATE users SET display_name=?, email=?, bio=?, city=?, avatar_color=?, yearly_goal=? WHERE id=?",
                     (display, email, bio, city, color, yearly, user_id))
        conn.commit()
    except sqlite3.IntegrityError:
        return {"email": t("هذا البريد مستخدم لحساب آخر.")}
    return {}


# -- preferences ----------------------------------------------------------------------------------
def get_preferences(conn, user_id: int) -> dict:
    goals = [r["slug"] for r in conn.execute(
        "SELECT g.slug FROM user_goals ug JOIN reading_goals g ON g.id=ug.goal_id WHERE ug.user_id=? ORDER BY g.id",
        (user_id,))]
    genres = [r["slug"] for r in conn.execute(
        "SELECT g.slug FROM user_genres ug JOIN genres g ON g.id=ug.genre_id WHERE ug.user_id=? ORDER BY g.id",
        (user_id,))]
    row = conn.execute("SELECT reading_level FROM user_preferences WHERE user_id=?", (user_id,)).fetchone()
    return {"goals": goals, "genres": genres, "level": row["reading_level"] if row else None}


def save_preferences(conn, user_id: int, goals, genres, level) -> None:
    valid_goals = {r["slug"]: r["id"] for r in conn.execute("SELECT id, slug FROM reading_goals")}
    valid_genres = {r["slug"]: r["id"] for r in conn.execute("SELECT id, slug FROM genres")}
    level = level if level in LEVELS else None
    with conn:
        conn.execute("DELETE FROM user_goals WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM user_genres WHERE user_id=?", (user_id,))
        conn.executemany("INSERT OR IGNORE INTO user_goals(user_id, goal_id) VALUES (?,?)",
                         [(user_id, valid_goals[g]) for g in goals if g in valid_goals])
        conn.executemany("INSERT OR IGNORE INTO user_genres(user_id, genre_id) VALUES (?,?)",
                         [(user_id, valid_genres[g]) for g in genres if g in valid_genres])
        conn.execute("INSERT INTO user_preferences(user_id, reading_level, updated_at) VALUES (?,?,datetime('now')) "
                     "ON CONFLICT(user_id) DO UPDATE SET reading_level=excluded.reading_level, updated_at=excluded.updated_at",
                     (user_id, level))


# -- recommendation context -----------------------------------------------------------------------
def build_context(conn, user_id: int | None, goals=None, genres=None, level=None) -> UserContext:
    """Explicit goals/genres/level (from the request) win; otherwise the saved preferences are used."""
    ctx = UserContext(goals=list(goals or []), genres=list(genres or []), level=level or None)
    if user_id is None:
        return ctx
    prefs = get_preferences(conn, user_id)
    if goals is None:
        ctx.goals = prefs["goals"]
    if genres is None:
        ctx.genres = prefs["genres"]
    if level is None:
        ctx.level = prefs["level"]
    ctx.ratings = {r["book_id"]: r["rating"] for r in conn.execute("SELECT book_id, rating FROM ratings WHERE user_id=?", (user_id,))}
    ctx.favorites = {r["book_id"] for r in conn.execute("SELECT book_id FROM favorites WHERE user_id=?", (user_id,))}
    ctx.read_ids = {r["book_id"] for r in conn.execute(
        "SELECT book_id FROM reading_history WHERE user_id=? AND status='read'", (user_id,))}
    ctx.exclude_ids = hidden_ids(conn, user_id)
    return ctx


# -- "لا يهمني": books hidden from one user's recommendations -------------------------------------
MAX_HIDDEN = 1000


def hidden_ids(conn, user_id: int | None) -> set[int]:
    if user_id is None:
        return set()
    return {r["book_id"] for r in conn.execute("SELECT book_id FROM hidden_books WHERE user_id=?", (user_id,))}


def hide_book(conn, user_id: int, book_id: int) -> bool:
    """Hide a book for this user. Idempotent. Returns False only when a NEW hide would exceed MAX_HIDDEN."""
    if conn.execute("SELECT 1 FROM hidden_books WHERE user_id=? AND book_id=?", (user_id, book_id)).fetchone():
        return True
    if conn.execute("SELECT COUNT(*) FROM hidden_books WHERE user_id=?", (user_id,)).fetchone()[0] >= MAX_HIDDEN:
        return False
    conn.execute("INSERT OR IGNORE INTO hidden_books(user_id, book_id) VALUES (?,?)", (user_id, book_id))
    conn.commit()
    return True


def unhide_book(conn, user_id: int, book_id: int) -> None:
    conn.execute("DELETE FROM hidden_books WHERE user_id=? AND book_id=?", (user_id, book_id))
    conn.commit()


# -- profile statistics ---------------------------------------------------------------------------
def profile_stats(conn, user_id: int) -> dict:
    year = str(datetime.now().year)
    one = lambda sql, *a: conn.execute(sql, a).fetchone()
    ratings = one("SELECT COUNT(*) n, AVG(rating) avg FROM ratings WHERE user_id=?", user_id)
    return {
        "ratings": ratings["n"],
        "avg_given": None if ratings["avg"] is None else round(ratings["avg"], 2),
        "favorites": one("SELECT COUNT(*) n FROM favorites WHERE user_id=?", user_id)["n"],
        "read": one("SELECT COUNT(*) n FROM reading_history WHERE user_id=? AND status='read'", user_id)["n"],
        "reading": one("SELECT COUNT(*) n FROM reading_history WHERE user_id=? AND status='reading'", user_id)["n"],
        "want": one("SELECT COUNT(*) n FROM reading_history WHERE user_id=? AND status='want'", user_id)["n"],
        "unrated_read": one("SELECT COUNT(*) n FROM reading_history h WHERE h.user_id=? AND h.status='read' AND NOT EXISTS "
                            "(SELECT 1 FROM ratings r WHERE r.user_id=h.user_id AND r.book_id=h.book_id)", user_id)["n"],
        "read_this_year": one("SELECT COUNT(*) n FROM reading_history WHERE user_id=? AND status='read' "
                              "AND substr(COALESCE(finished_at, updated_at),1,4)=?", user_id, year)["n"],
        "year": year,
    }
