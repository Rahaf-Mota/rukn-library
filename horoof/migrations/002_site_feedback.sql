-- Migration 002: website-satisfaction ratings.
-- Completely separate from `ratings` (book ratings): nothing in horoof/ml reads this table.
-- One CURRENT rating per signed-in user, or per anonymous guest (hashed, random cookie key; no IP or other identity stored).
CREATE TABLE site_feedback (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER REFERENCES users(id) ON DELETE CASCADE,
    guest_key  TEXT CHECK (guest_key IS NULL OR length(guest_key) = 64),
    rating     INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
    comment    TEXT NOT NULL DEFAULT '' CHECK (length(comment) <= 500),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK ((user_id IS NOT NULL AND guest_key IS NULL) OR (user_id IS NULL AND guest_key IS NOT NULL))
);
CREATE UNIQUE INDEX uq_site_feedback_user  ON site_feedback(user_id)   WHERE user_id IS NOT NULL;
CREATE UNIQUE INDEX uq_site_feedback_guest ON site_feedback(guest_key) WHERE guest_key IS NOT NULL;
CREATE INDEX idx_site_feedback_updated ON site_feedback(updated_at);
