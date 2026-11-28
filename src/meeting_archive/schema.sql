-- meeting-archive schema (SQLite).
-- Provider-neutral: every adapter maps its data into these tables.
-- Bump PRAGMA user_version and add a migration in store.py on any change.

PRAGMA user_version = 1;

-- One row per meeting, from any provider.
CREATE TABLE IF NOT EXISTS meetings (
    id            TEXT PRIMARY KEY,           -- "<source>:<source_id>", stable across re-imports
    source        TEXT NOT NULL,              -- adapter name, e.g. 'jamie', 'granola'
    source_id     TEXT NOT NULL,              -- the provider's own meeting id
    title         TEXT NOT NULL,
    start_utc     TEXT NOT NULL,              -- ISO-8601, UTC
    end_utc       TEXT,
    short_summary TEXT NOT NULL DEFAULT '',
    summary       TEXT NOT NULL DEFAULT '',   -- provider's AI summary (Markdown); regenerable
    notes         TEXT NOT NULL DEFAULT '',   -- notes the user typed
    tasks         TEXT NOT NULL DEFAULT '',
    transcript    TEXT NOT NULL DEFAULT '',   -- the part worth protecting
    url           TEXT,                       -- link back to the meeting in the provider's app
    incomplete    INTEGER NOT NULL DEFAULT 0, -- 1 if the provider withheld content (e.g. plan-locked)
    raw_json      TEXT NOT NULL,              -- provider's original record, untouched
    imported_at   TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (source, source_id)
);
CREATE INDEX IF NOT EXISTS meetings_start ON meetings(start_utc);

-- Attendees as rows so "every meeting with X" is a simple query.
CREATE TABLE IF NOT EXISTS attendees (
    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    email      TEXT NOT NULL COLLATE NOCASE,
    name       TEXT,
    PRIMARY KEY (meeting_id, email)
);
CREATE INDEX IF NOT EXISTS attendees_email ON attendees(email);

CREATE TABLE IF NOT EXISTS tags (
    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    tag        TEXT NOT NULL,
    PRIMARY KEY (meeting_id, tag)
);

-- Full-text search over the text columns, kept in sync by triggers.
CREATE VIRTUAL TABLE IF NOT EXISTS meetings_fts USING fts5(
    title, summary, notes, tasks, transcript,
    content='meetings', content_rowid='rowid', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS meetings_ai AFTER INSERT ON meetings BEGIN
    INSERT INTO meetings_fts(rowid, title, summary, notes, tasks, transcript)
    VALUES (new.rowid, new.title, new.summary, new.notes, new.tasks, new.transcript);
END;
CREATE TRIGGER IF NOT EXISTS meetings_ad AFTER DELETE ON meetings BEGIN
    INSERT INTO meetings_fts(meetings_fts, rowid, title, summary, notes, tasks, transcript)
    VALUES ('delete', old.rowid, old.title, old.summary, old.notes, old.tasks, old.transcript);
END;
CREATE TRIGGER IF NOT EXISTS meetings_au AFTER UPDATE ON meetings BEGIN
    INSERT INTO meetings_fts(meetings_fts, rowid, title, summary, notes, tasks, transcript)
    VALUES ('delete', old.rowid, old.title, old.summary, old.notes, old.tasks, old.transcript);
    INSERT INTO meetings_fts(rowid, title, summary, notes, tasks, transcript)
    VALUES (new.rowid, new.title, new.summary, new.notes, new.tasks, new.transcript);
END;

-- One row per import/sync run, so a silently broken sync is visible.
CREATE TABLE IF NOT EXISTS sync_runs (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL,                -- 'ok' | 'error'
    seen        INTEGER NOT NULL DEFAULT 0,
    inserted    INTEGER NOT NULL DEFAULT 0,
    updated     INTEGER NOT NULL DEFAULT 0,
    detail      TEXT
);
