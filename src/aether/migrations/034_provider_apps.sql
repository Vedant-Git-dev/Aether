ALTER TABLE provider_connections
    ADD COLUMN IF NOT EXISTS disabled_apps TEXT[] NOT NULL DEFAULT '{}';
