CREATE TABLE IF NOT EXISTS memory_access (
    id smallint PRIMARY KEY CHECK (id = 1),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    controls_enc bytea,
    key_version text,
    CHECK ((revision = 0 AND controls_enc IS NULL AND key_version IS NULL)
        OR (revision > 0 AND controls_enc IS NOT NULL AND key_version IS NOT NULL))
);
INSERT INTO memory_access (id) VALUES (1) ON CONFLICT DO NOTHING;
