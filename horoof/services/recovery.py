"""Password recovery tokens: random, hashed at rest, short-lived, single-use. No mail or web code here."""
from __future__ import annotations

import hashlib
import secrets
import time

from werkzeug.security import generate_password_hash

TOKEN_BYTES = 32            # 256 bits


def _hash(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def issue(conn, user_id: int, ttl_seconds: int, now: float | None = None) -> str:
    """New token for the user; every older unused token of that user is deleted. Returns the raw token (shown once)."""
    now = int(now if now is not None else time.time())
    token = secrets.token_urlsafe(TOKEN_BYTES)
    with conn:
        conn.execute("DELETE FROM password_resets WHERE expires_at < ? OR user_id = ?", (now, user_id))
        conn.execute("INSERT INTO password_resets(user_id, token_hash, created_at, expires_at) VALUES (?,?,?,?)",
                     (user_id, _hash(token), now, now + int(ttl_seconds)))
    return token


def lookup(conn, token: str, now: float | None = None):
    """The user row owning a valid (unused, unexpired) token, else None."""
    if not token or len(token) > 200:
        return None
    now = int(now if now is not None else time.time())
    return conn.execute(
        "SELECT u.* FROM password_resets r JOIN users u ON u.id = r.user_id "
        "WHERE r.token_hash = ? AND r.used_at IS NULL AND r.expires_at > ?", (_hash(token), now)).fetchone()


def consume(conn, token: str, new_password: str, now: float | None = None) -> int | None:
    """Atomically claim the token and set the new password. Returns the user id, or None if the token is not valid.
    Changing password_hash also ends every existing session (see users.password_version)."""
    now = int(now if now is not None else time.time())
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT id, user_id FROM password_resets WHERE token_hash=? AND used_at IS NULL AND expires_at>?",
                           (_hash(token), now)).fetchone()
        claimed = row is not None and conn.execute(
            "UPDATE password_resets SET used_at=? WHERE id=? AND used_at IS NULL", (now, row["id"])).rowcount == 1
        if not claimed:
            conn.rollback()
            return None
        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new_password), row["user_id"]))
        conn.execute("DELETE FROM password_resets WHERE user_id=?", (row["user_id"],))      # also invalidates any other link
        conn.commit()
        return row["user_id"]
    except Exception:
        conn.rollback()
        raise


def revoke_all(conn, user_id: int) -> None:
    conn.execute("DELETE FROM password_resets WHERE user_id=?", (user_id,))
    conn.commit()
