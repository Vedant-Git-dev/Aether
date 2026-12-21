-- Temporary owner-only material. Exchange links share one sealed passage.
CREATE TABLE IF NOT EXISTS work_evidence (
    id bigserial PRIMARY KEY,
    scope_token bytea NOT NULL,
    exchange_tokens bytea[] NOT NULL CHECK (cardinality(exchange_tokens) BETWEEN 1 AND 64),
    source_token bytea NOT NULL,
    passage_token bytea NOT NULL,
    workspace_id bigint REFERENCES workspace_files(id) ON DELETE CASCADE,
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    body_enc bytea NOT NULL,
    key_version text NOT NULL,
    UNIQUE (scope_token, passage_token),
    CHECK (expires_at <= observed_at + interval '24 hours')
);
CREATE INDEX IF NOT EXISTS evidence_scope ON work_evidence(scope_token, observed_at);
CREATE INDEX IF NOT EXISTS evidence_source ON work_evidence(source_token, observed_at);
CREATE INDEX IF NOT EXISTS evidence_workspace ON work_evidence(workspace_id);
CREATE INDEX IF NOT EXISTS evidence_expiry ON work_evidence(expires_at);
