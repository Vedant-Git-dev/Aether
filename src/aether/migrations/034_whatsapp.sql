CREATE SEQUENCE IF NOT EXISTS whatsapp_generation;

CREATE TABLE IF NOT EXISTS whatsapp_links (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    binding_enc BYTEA NOT NULL,
    key_version TEXT NOT NULL,
    revision BIGINT NOT NULL DEFAULT 0,
    generation BIGINT NOT NULL DEFAULT nextval('whatsapp_generation'),
    lease_until TIMESTAMPTZ,
    revoked BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE UNIQUE INDEX IF NOT EXISTS whatsapp_single_link ON whatsapp_links ((true));

CREATE TABLE IF NOT EXISTS whatsapp_keys (
    id UUID PRIMARY KEY,
    link_id BIGINT NOT NULL REFERENCES whatsapp_links(id) ON DELETE CASCADE,
    lookup_token BYTEA NOT NULL UNIQUE,
    token_version TEXT NOT NULL,
    record_enc BYTEA NOT NULL,
    key_version TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS whatsapp_sync (
    id UUID PRIMARY KEY,
    link_id BIGINT NOT NULL REFERENCES whatsapp_links(id) ON DELETE CASCADE,
    lookup_token BYTEA NOT NULL UNIQUE,
    token_version TEXT NOT NULL,
    record_enc BYTEA NOT NULL,
    key_version TEXT NOT NULL
);
