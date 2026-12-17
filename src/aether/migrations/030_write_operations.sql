CREATE TABLE IF NOT EXISTS write_operations (
    id BIGSERIAL PRIMARY KEY,
    intent_token BYTEA NOT NULL UNIQUE,
    effect_token BYTEA NOT NULL,
    key_token BYTEA NOT NULL,
    key_version TEXT NOT NULL,
    approval_id BIGINT UNIQUE REFERENCES pending_approvals(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    dispatched_at TIMESTAMPTZ,
    binding_enc BYTEA NOT NULL,
    receipt_enc BYTEA
);

CREATE INDEX IF NOT EXISTS write_operations_effect_idx ON write_operations (effect_token);
