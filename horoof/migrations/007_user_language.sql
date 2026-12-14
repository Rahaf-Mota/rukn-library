-- Migration 007: the user's chosen interface language ('ar' or 'en'); NULL = never chosen (the cookie / default applies).
ALTER TABLE users ADD COLUMN language TEXT CHECK (language IS NULL OR language IN ('ar', 'en'));
