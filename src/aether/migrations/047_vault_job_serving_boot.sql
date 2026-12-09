ALTER TABLE vault_job ADD COLUMN serving_boot BYTEA
    CHECK (octet_length(serving_boot) = 16);
