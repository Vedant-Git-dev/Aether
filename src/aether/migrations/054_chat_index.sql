CREATE TABLE IF NOT EXISTS vault_chat_index (
    event_id BIGINT PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
    model_token BYTEA,
    indexed_at TIMESTAMPTZ,
    retry_at TIMESTAMPTZ,
    failures INTEGER NOT NULL DEFAULT 0
);
