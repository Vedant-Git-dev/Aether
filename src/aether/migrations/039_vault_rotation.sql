CREATE TABLE IF NOT EXISTS vault_rotation (
    vault_id BYTEA PRIMARY KEY REFERENCES vault_state(vault_id) ON DELETE CASCADE,
    base_digest BYTEA NOT NULL CHECK (octet_length(base_digest) = 32),
    digest BYTEA NOT NULL CHECK (octet_length(digest) = 32),
    epoch BIGINT NOT NULL CHECK (epoch >= 1),
    category TEXT NOT NULL CHECK (
        category IN ('credentials', 'ingress', 'media', 'memory', 'operations', 'workspace')
    ),
    state TEXT NOT NULL CHECK (state IN ('prepared', 'committed'))
);

CREATE TABLE IF NOT EXISTS vault_retired_device (
    vault_id BYTEA NOT NULL REFERENCES vault_state(vault_id) ON DELETE CASCADE,
    device_id BYTEA NOT NULL CHECK (octet_length(device_id) = 16),
    signer_id BYTEA NOT NULL CHECK (octet_length(signer_id) = 32),
    PRIMARY KEY (vault_id, device_id),
    UNIQUE (vault_id, signer_id)
);
