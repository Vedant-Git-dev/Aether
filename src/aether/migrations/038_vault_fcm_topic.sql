ALTER TABLE vault_state ADD COLUMN IF NOT EXISTS fcm_topic text
    CHECK (fcm_topic ~ '^[A-Za-z0-9_-]{43}$');
