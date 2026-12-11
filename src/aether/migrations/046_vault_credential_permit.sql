CREATE TABLE vault_credential_permit (
    vault_id BYTEA NOT NULL REFERENCES vault_state(vault_id) ON DELETE CASCADE,
    permit_id BYTEA NOT NULL CHECK (octet_length(permit_id) = 16),
    epoch BIGINT NOT NULL,
    manifest_digest BYTEA NOT NULL CHECK (octet_length(manifest_digest) = 32),
    session_hash BYTEA NOT NULL CHECK (octet_length(session_hash) = 32),
    fingerprint BYTEA NOT NULL CHECK (octet_length(fingerprint) = 32),
    use_case TEXT NOT NULL CHECK (use_case IN ('panel.credential_set', 'panel.credential_remove')),
    label TEXT NOT NULL CHECK (length(label) BETWEEN 1 AND 120),
    expires BIGINT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'active', 'complete', 'cancelled')),
    PRIMARY KEY (vault_id, permit_id),
    UNIQUE (vault_id, fingerprint)
);
CREATE INDEX vault_credential_permit_pending_idx ON vault_credential_permit (vault_id, expires)
    WHERE state = 'pending';
