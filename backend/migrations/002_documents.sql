-- Day 3: document ownership and object-store keys.
-- Additive only. No existing table or column is dropped or rewritten.

CREATE TABLE IF NOT EXISTS documents (
    id            TEXT PRIMARY KEY,
    user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    session_id    TEXT NOT NULL REFERENCES auth_sessions(id) ON DELETE CASCADE,
    filename      TEXT NOT NULL,
    file_type     TEXT NOT NULL CHECK (file_type IN ('pdf', 'docx')),
    size_bytes    BIGINT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('uploaded', 'processing', 'ready', 'failed')),
    error_code    TEXT,
    error         TEXT,
    page_count    INTEGER,
    chunk_count   INTEGER NOT NULL DEFAULT 0,
    object_key    TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS documents_user_idx ON documents(user_id);
CREATE INDEX IF NOT EXISTS documents_session_idx ON documents(session_id);
CREATE UNIQUE INDEX IF NOT EXISTS documents_object_key_idx ON documents(object_key);
