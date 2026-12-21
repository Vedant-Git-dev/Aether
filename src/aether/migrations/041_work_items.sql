-- Owner-authored objectives, independent of the execution queues.
CREATE TABLE IF NOT EXISTS work_items (
    id uuid PRIMARY KEY,
    owner_token bytea NOT NULL,
    scope_token bytea NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    status text NOT NULL CHECK (status IN ('active','waiting','paused','completed','cancelled','archived')),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    key_version text NOT NULL,
    body_enc bytea NOT NULL
);
CREATE INDEX IF NOT EXISTS work_home ON work_items(scope_token,status,updated_at DESC);
CREATE INDEX IF NOT EXISTS work_owner ON work_items(owner_token,id);
