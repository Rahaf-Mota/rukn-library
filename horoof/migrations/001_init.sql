-- Horoof schema, migration 001.
-- Imported dataset records (dataset_ratings) are kept apart from records created
-- by Horoof users (ratings, favorites, reading_history).

CREATE TABLE users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE CHECK (length(username) BETWEEN 3 AND 32),
    email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    display_name  TEXT NOT NULL CHECK (length(display_name) BETWEEN 1 AND 60),
    bio           TEXT NOT NULL DEFAULT '' CHECK (length(bio) <= 400),
    city          TEXT NOT NULL DEFAULT '' CHECK (length(city) <= 60),
    avatar_color  TEXT NOT NULL DEFAULT '#0B1F3F',
    yearly_goal   INTEGER NOT NULL DEFAULT 12 CHECK (yearly_goal BETWEEN 0 AND 1000),
    is_admin      INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    last_login_at TEXT
);

CREATE TABLE books (
    id                        INTEGER PRIMARY KEY,          -- = dataset book_id when imported
    goodreads_book_id         INTEGER,
    title                     TEXT NOT NULL CHECK (length(title) > 0),
    authors                   TEXT NOT NULL DEFAULT '',
    description               TEXT NOT NULL DEFAULT '',
    language_code             TEXT NOT NULL DEFAULT '',
    original_publication_year INTEGER,
    average_rating            REAL CHECK (average_rating IS NULL OR average_rating BETWEEN 0 AND 5),
    ratings_count             INTEGER NOT NULL DEFAULT 0 CHECK (ratings_count >= 0),
    image_url                 TEXT NOT NULL DEFAULT '',
    reading_level             TEXT NOT NULL DEFAULT 'intermediate'
                              CHECK (reading_level IN ('beginner', 'intermediate', 'advanced')),
    reading_level_source      TEXT NOT NULL DEFAULT 'auto' CHECK (reading_level_source IN ('auto', 'manual')),
    source                    TEXT NOT NULL DEFAULT 'dataset' CHECK (source IN ('dataset', 'sample', 'admin')),
    search_text               TEXT NOT NULL DEFAULT '',     -- normalised title/authors/tags for search
    created_at                TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE genres (
    id      INTEGER PRIMARY KEY,
    slug    TEXT NOT NULL UNIQUE,
    name_ar TEXT NOT NULL,
    name_en TEXT NOT NULL
);

CREATE TABLE book_genres (
    book_id  INTEGER NOT NULL REFERENCES books(id)  ON DELETE CASCADE,
    genre_id INTEGER NOT NULL REFERENCES genres(id) ON DELETE CASCADE,
    PRIMARY KEY (book_id, genre_id)
) WITHOUT ROWID;

CREATE TABLE book_tags (
    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    tag     TEXT NOT NULL,
    count   INTEGER NOT NULL DEFAULT 1 CHECK (count >= 0),
    PRIMARY KEY (book_id, tag)
) WITHOUT ROWID;

CREATE TABLE reading_goals (
    id             INTEGER PRIMARY KEY,
    slug           TEXT NOT NULL UNIQUE,
    name_ar        TEXT NOT NULL,
    name_en        TEXT NOT NULL,
    description_ar TEXT NOT NULL DEFAULT '',
    icon           TEXT NOT NULL DEFAULT 'book',
    keywords       TEXT NOT NULL DEFAULT '[]',   -- JSON list, editable by the admin
    tag_hints      TEXT NOT NULL DEFAULT '[]'    -- JSON list, editable by the admin
);

CREATE TABLE book_goal_mappings (
    book_id  INTEGER NOT NULL REFERENCES books(id)         ON DELETE CASCADE,
    goal_id  INTEGER NOT NULL REFERENCES reading_goals(id) ON DELETE CASCADE,
    score    REAL NOT NULL CHECK (score BETWEEN 0 AND 1),
    source   TEXT NOT NULL DEFAULT 'auto' CHECK (source IN ('auto', 'manual')),
    evidence TEXT NOT NULL DEFAULT '[]',          -- JSON list of matched tags / keywords
    PRIMARY KEY (book_id, goal_id)
) WITHOUT ROWID;

-- Ratings that belong to the imported dataset (anonymous ids, never mixed with real users).
CREATE TABLE dataset_ratings (
    dataset_user_id INTEGER NOT NULL,
    book_id         INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    rating          INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
    PRIMARY KEY (dataset_user_id, book_id)
) WITHOUT ROWID;

-- Ratings created by Horoof users.
CREATE TABLE ratings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    book_id    INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    rating     INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, book_id)
);

CREATE TABLE user_preferences (
    user_id       INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    reading_level TEXT CHECK (reading_level IS NULL OR reading_level IN ('beginner', 'intermediate', 'advanced')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE user_goals (
    user_id INTEGER NOT NULL REFERENCES users(id)         ON DELETE CASCADE,
    goal_id INTEGER NOT NULL REFERENCES reading_goals(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, goal_id)
) WITHOUT ROWID;

CREATE TABLE user_genres (
    user_id  INTEGER NOT NULL REFERENCES users(id)  ON DELETE CASCADE,
    genre_id INTEGER NOT NULL REFERENCES genres(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, genre_id)
) WITHOUT ROWID;

CREATE TABLE favorites (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    book_id    INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, book_id)
) WITHOUT ROWID;

CREATE TABLE reading_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    book_id     INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    status      TEXT NOT NULL CHECK (status IN ('want', 'reading', 'read')),
    finished_at TEXT,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, book_id)
);

CREATE TABLE model_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    data_source       TEXT NOT NULL,
    n_books           INTEGER NOT NULL,
    n_dataset_ratings INTEGER NOT NULL,
    n_user_ratings    INTEGER NOT NULL,
    config_json       TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE evaluation_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    data_source  TEXT NOT NULL,
    config_json  TEXT NOT NULL,
    results_json TEXT NOT NULL
);

CREATE TABLE app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX idx_books_title          ON books(title);
CREATE INDEX idx_books_rating         ON books(average_rating DESC, ratings_count DESC);
CREATE INDEX idx_books_level          ON books(reading_level);
CREATE INDEX idx_book_genres_genre    ON book_genres(genre_id);
CREATE INDEX idx_goal_map_goal        ON book_goal_mappings(goal_id, score DESC);
CREATE INDEX idx_dataset_ratings_book ON dataset_ratings(book_id);
CREATE INDEX idx_ratings_book         ON ratings(book_id);
CREATE INDEX idx_history_user         ON reading_history(user_id, status);
CREATE INDEX idx_favorites_user       ON favorites(user_id, created_at DESC);
