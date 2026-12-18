ALTER TABLE alerts
    ADD COLUMN IF NOT EXISTS revision UUID NOT NULL DEFAULT gen_random_uuid(),
    ADD COLUMN IF NOT EXISTS evaluated INT8MULTIRANGE NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS underway BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE alert_notifications
    ADD COLUMN IF NOT EXISTS revision UUID,
    ADD COLUMN IF NOT EXISTS child_state TEXT,
    ADD COLUMN IF NOT EXISTS approval_id BIGINT,
    ADD COLUMN IF NOT EXISTS operation_id TEXT;

ALTER TABLE scheduled_actions
    ADD COLUMN IF NOT EXISTS revision UUID NOT NULL DEFAULT gen_random_uuid(),
    ADD COLUMN IF NOT EXISTS approval_id BIGINT,
    ADD COLUMN IF NOT EXISTS operation_id TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS alert_revision_idx ON alerts(revision);
CREATE UNIQUE INDEX IF NOT EXISTS job_revision_idx ON scheduled_actions(revision);
