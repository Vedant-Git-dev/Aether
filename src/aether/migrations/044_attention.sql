-- A single sealed owner preference and bounded notice ledger. No queued text.
ALTER TABLE memory_access ADD COLUMN IF NOT EXISTS attention_enc bytea;
ALTER TABLE memory_access ADD COLUMN IF NOT EXISTS attention_key_version text;
CREATE INDEX IF NOT EXISTS alert_notifications_event_idx
    ON alert_notifications(event_id) WHERE event_id IS NOT NULL;
