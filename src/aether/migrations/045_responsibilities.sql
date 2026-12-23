-- The owner's standing directions are separate from general chat behavior.
ALTER TABLE agent_settings ADD COLUMN IF NOT EXISTS responsibilities_enc BYTEA;
