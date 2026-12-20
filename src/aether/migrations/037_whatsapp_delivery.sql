ALTER TABLE write_operations
    ADD COLUMN IF NOT EXISTS wake_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS context_id UUID,
    ADD COLUMN IF NOT EXISTS media_id BIGINT;

CREATE INDEX IF NOT EXISTS write_operations_wake_idx ON write_operations(wake_at)
    WHERE status IN ('queued', 'typing', 'canceling');
