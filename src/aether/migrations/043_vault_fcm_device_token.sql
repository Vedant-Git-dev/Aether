ALTER TABLE vault_state ADD COLUMN fcm_device_token TEXT
    CHECK (
        char_length(fcm_device_token) BETWEEN 32 AND 512
        AND fcm_device_token ~ '^[A-Za-z0-9_.:-]+$'
    );
