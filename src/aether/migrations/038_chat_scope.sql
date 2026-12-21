ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS scope_token bytea;
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS exchange_token bytea;
CREATE INDEX IF NOT EXISTS chat_messages_scope_recent ON chat_messages (scope_token, id DESC)
    WHERE scope_token IS NOT NULL;
ALTER TABLE memory_chunks ADD COLUMN IF NOT EXISTS scope_token bytea;
