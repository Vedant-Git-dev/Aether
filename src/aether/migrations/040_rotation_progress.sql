ALTER TABLE processed_updates ADD COLUMN IF NOT EXISTS identity_enc BYTEA;

CREATE TABLE IF NOT EXISTS vault_rotation_lookup (
    vault_id BYTEA NOT NULL REFERENCES vault_state(vault_id) ON DELETE CASCADE,
    domain TEXT NOT NULL CHECK (domain IN ('event.dedup', 'processed.update')),
    version BIGINT NOT NULL CHECK (version >= 1),
    PRIMARY KEY (vault_id, domain, version)
);

CREATE TABLE IF NOT EXISTS vault_rotation_shadow (
    vault_id BYTEA NOT NULL REFERENCES vault_rotation(vault_id) ON DELETE CASCADE,
    digest BYTEA NOT NULL CHECK (octet_length(digest) = 32),
    table_name TEXT NOT NULL,
    row_digest BYTEA NOT NULL CHECK (octet_length(row_digest) = 32),
    source_digest BYTEA NOT NULL CHECK (octet_length(source_digest) = 32),
    payload_enc BYTEA NOT NULL,
    PRIMARY KEY (vault_id, digest, table_name, row_digest)
);
