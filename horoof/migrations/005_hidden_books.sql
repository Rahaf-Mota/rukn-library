-- "لا يهمني هذا الكتاب": per-user exclusion from personal recommendations only.
-- Hiding is by book_id and independent of ratings, favourites and reading status.
-- The 1000-per-user cap is enforced in application code (services/users.py).
CREATE TABLE hidden_books (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    book_id    INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, book_id)
) WITHOUT ROWID;
CREATE INDEX idx_hidden_books_book ON hidden_books(book_id);
