-- Migration 003: ISBNs for imported books (only values that pass the ISBN check-digit test are ever stored; '' = unavailable).
ALTER TABLE books ADD COLUMN isbn   TEXT NOT NULL DEFAULT '';   -- ISBN-10
ALTER TABLE books ADD COLUMN isbn13 TEXT NOT NULL DEFAULT '';   -- ISBN-13
