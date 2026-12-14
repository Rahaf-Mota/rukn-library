-- Migration 004: result of checking a book's cover (server-side cache; the book rows themselves are never modified).
CREATE TABLE IF NOT EXISTS cover_cache (
  book_id    INTEGER PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
  status     TEXT NOT NULL CHECK (status IN ('ok','missing','error')),  -- ok: image fetched+validated; missing: no source has it; error: sources unreachable (retry later)
  basis      TEXT NOT NULL DEFAULT '',   -- identifier that matched the book: goodreads_id | isbn13 | isbn10
  source     TEXT NOT NULL DEFAULT '',   -- goodreads | openlibrary
  width      INTEGER, height INTEGER, bytes INTEGER,
  file       TEXT NOT NULL DEFAULT '',   -- file name inside the cover folder
  checked_at INTEGER NOT NULL            -- unix seconds
);
