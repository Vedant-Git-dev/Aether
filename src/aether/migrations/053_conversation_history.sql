ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS conversation_token BYTEA;
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS vault_job_id BYTEA;
CREATE INDEX IF NOT EXISTS chat_messages_conversation_idx
    ON chat_messages (conversation_token, id DESC) WHERE conversation_token IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS chat_messages_vault_turn_idx
    ON chat_messages (vault_job_id, direction);
