CREATE TABLE vault_delegate (
    vault_id BYTEA PRIMARY KEY REFERENCES vault_state(vault_id) ON DELETE CASCADE,
    device_id BYTEA NOT NULL CHECK (octet_length(device_id) = 16),
    grant_id BYTEA NOT NULL CHECK (octet_length(grant_id) = 16),
    sequence BIGINT NOT NULL CHECK (sequence BETWEEN 1 AND 9007199254740991),
    epoch BIGINT NOT NULL CHECK (epoch >= 1),
    manifest_digest BYTEA NOT NULL CHECK (octet_length(manifest_digest) = 32),
    certificate_digest BYTEA NOT NULL CHECK (octet_length(certificate_digest) = 32),
    expires_at BIGINT NOT NULL CHECK (expires_at >= 1),
    task_limit INTEGER CHECK (task_limit BETWEEN 1 AND 100000),
    consumed BIGINT NOT NULL DEFAULT 0 CHECK (consumed >= 0 AND consumed <= task_limit),
    use_cases TEXT[] NOT NULL CHECK (cardinality(use_cases) BETWEEN 1 AND 128),
    refs JSONB NOT NULL CHECK (jsonb_typeof(refs) = 'array'),
    state TEXT NOT NULL CHECK (state IN ('pending', 'active', 'revoking', 'revoked')),
    verified_at BIGINT,
    revoke_digest BYTEA NOT NULL CHECK (octet_length(revoke_digest) = 32)
);

CREATE TABLE vault_job (
    vault_id BYTEA NOT NULL REFERENCES vault_state(vault_id) ON DELETE CASCADE,
    job_id BYTEA NOT NULL CHECK (octet_length(job_id) = 16),
    fingerprint BYTEA NOT NULL CHECK (octet_length(fingerprint) = 32),
    epoch BIGINT NOT NULL CHECK (epoch >= 1),
    manifest_digest BYTEA NOT NULL CHECK (octet_length(manifest_digest) = 32),
    parent_sequence BIGINT NOT NULL CHECK (parent_sequence >= 0),
    owner_generation BIGINT NOT NULL CHECK (owner_generation >= 1),
    attempt BYTEA NOT NULL CHECK (octet_length(attempt) = 16),
    phase TEXT NOT NULL CHECK (phase IN ('waiting', 'claimed', 'running', 'complete', 'cancelled', 'review')),
    checkpoint INTEGER NOT NULL DEFAULT 0 CHECK (checkpoint >= 0),
    reason TEXT,
    claim_until TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (vault_id, job_id)
);
CREATE INDEX vault_job_waiting_idx ON vault_job (vault_id, updated_at)
    WHERE phase = 'waiting';

CREATE TABLE vault_access_notice (
    vault_id BYTEA NOT NULL REFERENCES vault_state(vault_id) ON DELETE CASCADE,
    grant_id BYTEA NOT NULL CHECK (octet_length(grant_id) = 16),
    transition TEXT NOT NULL CHECK (transition IN ('expired', 'exhausted')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    pushed_at TIMESTAMPTZ,
    PRIMARY KEY (vault_id, grant_id, transition)
);

ALTER TABLE scheduled_actions ADD COLUMN dispatch_bucket BIGINT;
ALTER TABLE alerts ADD COLUMN reminder_bucket BIGINT;
ALTER TABLE deliveries ADD COLUMN vault_job_id BYTEA;
CREATE UNIQUE INDEX deliveries_vault_job_idx ON deliveries (vault_job_id)
    WHERE vault_job_id IS NOT NULL;
CREATE INDEX alerts_due_bucket_idx ON alerts (reminder_bucket) WHERE status = 'active';
CREATE INDEX scheduled_actions_due_bucket_idx ON scheduled_actions (dispatch_bucket)
    WHERE status = 'pending';

CREATE TABLE vault_schedule_wake (
    vault_id BYTEA PRIMARY KEY REFERENCES vault_state(vault_id) ON DELETE CASCADE,
    sequence BIGINT NOT NULL,
    revision BIGINT NOT NULL CHECK (revision BETWEEN 1 AND 9007199254740991),
    nonce BYTEA NOT NULL CHECK (octet_length(nonce) = 32),
    due BIGINT,
    registered BOOLEAN NOT NULL DEFAULT false,
    received BOOLEAN NOT NULL DEFAULT false
);
