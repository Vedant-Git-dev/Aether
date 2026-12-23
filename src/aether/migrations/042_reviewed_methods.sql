-- Reserve optional synthesis calls separately from proactive tasks.
ALTER TABLE daily_counters ADD COLUMN IF NOT EXISTS summary_calls integer NOT NULL DEFAULT 0;

-- Only explicitly shared planning guides have a scoped equality token.
ALTER TABLE work_items ADD COLUMN IF NOT EXISTS method_token bytea;
CREATE INDEX IF NOT EXISTS work_methods ON work_items(method_token) WHERE method_token IS NOT NULL;
