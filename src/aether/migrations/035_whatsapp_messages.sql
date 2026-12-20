CREATE TABLE IF NOT EXISTS whatsapp_messages (
    event_id BIGINT PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
    media_id BIGINT REFERENCES media_blobs(id) ON DELETE SET NULL,
    pending BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS whatsapp_files ON whatsapp_messages(media_id) WHERE media_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS whatsapp_pending ON whatsapp_messages(event_id) WHERE pending;
